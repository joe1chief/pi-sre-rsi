import { readSync, writeSync } from "node:fs";

function exchange(request) {
  const fd = Number(process.env.SRE_FD);
  const packet = Buffer.from(JSON.stringify(request) + "\n");
  for (let offset = 0; offset < packet.length;) {
    offset += writeSync(fd, packet, offset, packet.length - offset);
  }
  const parts = [];
  for (;;) {
    const buf = Buffer.alloc(16384);
    const n = readSync(fd, buf, 0, buf.length, null);
    if (!n) throw new Error("Evaluator disconnected");
    parts.push(buf.subarray(0, n));
    if (buf[n - 1] === 10) return JSON.parse(Buffer.concat(parts).toString("utf8"));
  }
}

export default function(pi) {
  let calls = 0;
  const { specs, rules, stepLimit } = JSON.parse(process.env.SRE_INPUT);
  let terminal = false, reminded = false;
  pi.on("agent_before_settle", event => {
    if (terminal || reminded || !rules.remindBeforeStop) return;
    reminded = true;
    return { continue: true, entries: [...event.entries, {
      type: "custom_message", customType: "incomplete-stage", display: false,
      content: "Review the active task and submit its result if possible.",
    }] };
  });
  for (const {name, description, inputSchema} of specs) {
    pi.registerTool({
      name, label: name, description, parameters: inputSchema, executionMode: "sequential",
      async execute(id, args) {
        const answer = exchange({id, name, args});
        if (stepLimit && ++calls >= stepLimit - 1 && !answer.terminal) {
          pi.setActiveTools(["submit"]);
        }
        if (answer.error) throw new Error(answer.text);
        terminal = answer.terminal;
        return {content:[{type:"text",text:answer.text}],details:{kind:answer.kind,terminal}};
      },
    });
  }
}

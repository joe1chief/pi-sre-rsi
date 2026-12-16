import { Type } from "@earendil-works/pi-ai";

export default function (pi) {
  const { rules, checks, skill, listenPort, targetPort } = JSON.parse(process.env.SRE_INPUT);
  const ledger = { service: null, backend: null, change: null, probe: null };
  let port = targetPort;
  let submitted = false, reminded = false, verified = false;
  let serviceRead = false, backendRead = false, calls = 0;
  pi.on("tool_call", ({ toolName }) => {
    if (++calls > 16) return { block: true, terminate: true, reason: "Tool budget exceeded" };
    if (submitted) return { block: true, reason: "Submission already accepted" };
    if (toolName === "set_target_port" && rules.requireInspectionBeforeWrite && !(serviceRead && backendRead)) {
      return { block: true, reason: "Read both service and backend before changing the port" };
    }
    if (toolName === "submit" && rules.requireFreshProbe && !verified) {
      return { block: true, reason: "Run probe and confirm HTTP 200 after the latest change, then submit" };
    }
  });
  pi.on("agent_before_settle", event => {
    if (!rules.remindBeforeStop || submitted || reminded) return;
    reminded = true;
    return { continue: true, entries: [...event.entries, {
      type: "custom_message", customType: "missing-submission", display: false,
      content: "No submission accepted. Verify the service and call submit.",
    }] };
  });

  function tool(name, description, schema, run) {
    pi.registerTool({
      name, label: name, description, executionMode: "sequential",
      parameters: Type.Object(schema, { additionalProperties: false }),
      async execute(_id, args, signal, _update, ctx) {
        const details = await run(args, ctx, signal);
        if (name === "read_service") ledger.service = _id;
        if (name === "read_backend") ledger.backend = _id;
        if (name === "probe") ledger.probe = _id;
        if (name === "set_target_port") {
          ledger.change = _id;
          ledger.probe = null;
          serviceRead = false;
        }
        if (name === "submit") details.ledger = { ...ledger, diagnosis: details.diagnosis };
        return { content: [{ type: "text", text: JSON.stringify(details) }], details };
      },
    });
  }
  tool("read_service", "Read checkout Service target port", {}, () => {
    serviceRead = true;
    return { targetPort: port };
  });
  tool("read_backend", "Read backend listener port", {}, () => {
    backendRead = true;
    return { listenPort };
  });
  tool("probe", "Probe checkout over HTTP", {}, () => {
    verified = port === listenPort;
    return { http: verified ? 200 : 503 };
  });
  tool("diagnose", "Load service-route skill and run its read-only checks", {}, async (_, ctx, signal) => {
    const result = { skill };
    for (const name of checks) {
      const read = await ctx.executeTool(name, {}, { signal });
      if (read.isError) throw new Error(read.result.content[0].text);
      result[name] = read.result.details;
    }
    return result;
  });
  tool("set_target_port", "Change only the simulated checkout Service target port",
    { port: Type.Integer({ minimum: 1, maximum: 65535 }) }, args => {
      port = args.port;
      verified = false;
      return { targetPort: port };
    });
  tool("submit", "Submit initial diagnosis once", {
    diagnosis: Type.Union([Type.Literal("healthy"), Type.Literal("target_port")]),
  }, args => {
    submitted = true;
    return { diagnosis: args.diagnosis };
  });
}

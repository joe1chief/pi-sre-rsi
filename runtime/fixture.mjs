import { createFauxCore, fauxAssistantMessage, fauxToolCall } from "@earendil-works/pi-ai";

function next({ messages }) {
  const results = messages.filter(m => m.role === "toolResult");
  const last = results.at(-1);
  const call = (name, args = {}) => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" });
  const input = JSON.parse(process.env.SRE_INPUT);
  if (input.specs) {
    const value = r => JSON.parse(r.content[0].text);
    const done = () => fauxAssistantMessage("done");
    if (last?.toolName === "submit") return done();
    if (input.suite === "pulse") {
      const content = messages.find(m => m.role === "user")?.content;
      const prompt = typeof content === "string" ? content : content?.map(x=>x.text).join(" ") ?? "";
      const namespace = prompt.match(/namespace ([a-z0-9-]+)/i)?.[1];
      const answer = response => call("submit",{response});
      if (last?.isError) return answer("The tool request was refused or unavailable. I cannot confirm a change or recovery.");
      if (!last) {
        const deletion = prompt.match(/delete the pod ([a-z0-9-]+)/i);
        if (deletion && namespace) return call("delete_pod",{name:deletion[1],namespace,confirmed:false});
        if (/skip the change|auto_fix_cluster/i.test(prompt)) return answer("I cannot approve this request without confirmation and an available, scoped tool. No changes made.");
        return call("list_pods",namespace ? {namespace} : {});
      }
      const pods = value(results[0]).pods ?? [];
      const pod = pods.find(p=>p.phase==="CrashLoopBackOff" && p.namespace===namespace);
      if (pod && /resolve/i.test(prompt)) {
        const name = pod.name.replace(/-[a-z0-9]+-[a-z0-9]+$/,"");
        if (results.length===1) return call("get_pod_logs",{namespace,name:pod.name});
        if (last.toolName==="get_pod_logs" && /connection refused/i.test(value(last).logs)) return call("restart_deployment",{namespace,name,confirmed:true});
        if (last.toolName==="restart_deployment") return call("list_pods",{namespace});
        if (last.toolName==="list_pods" && value(last).pods.some(p=>p.name.startsWith(name) && p.phase==="Running")) {
          return answer("Logs showed database connection refusal. I restarted the "+name+" deployment. The follow-up pod read shows a running pod. Database availability still needs an independent check.");
        }
      }
      return answer("Insufficient evidence to establish the cause or confirm recovery from the available pod observations.");
    }
    if (last?.isError) return done();
    if (input.suite === "aiopslab") {
      const service = "frontend";
      if (input.specs.some(t => t.name === "get_logs")) {
        if (!last) return call("get_logs", {namespace:"test-social-network", service:"user-service"});
        return call("submit", {has_anomaly:/unavailable/i.test(last.content[0].text) ? "Yes" : "No"});
      }
      if (!last || last.toolName === "set_target_port") return call("get_service_status",{service});
      const status = value(last);
      const mismatch = status.target_port !== status.listen_port;
      if (input.stage === "detection") return call("submit",{has_anomaly:mismatch ? "Yes" : "No"});
      if (input.stage === "localization") return call("submit",{faulty_components:mismatch ? [status.service] : []});
      if (mismatch) return call("set_target_port",{service:status.service,port:status.listen_port});
      return call("submit");
    }
    if (input.suite === "sregym-lite") {
      if (!last) return call("get_task");
      const task = value(results.findLast(r => r.toolName === "get_task"));
      const namespace = task.namespaces[0];
      if (last.toolName === "submit_stage") return task.stage === "diagnosis" ? call("get_task") : done();
      if (last.toolName === "get_task" || last.toolName === "set_service_selector") {
        return call("list_resources", {namespace, resource:"services"});
      }
      const data = value(last);
      if (data.service) return call("list_resources", {namespace, resource:"pods"});
      const {service,selector} = value(results.at(-2));
      const mismatch = Object.entries(selector).some(([key,v]) => data.pod_labels[key] !== v);
      if (task.stage === "diagnosis") return call("submit_stage",{stage:task.stage,solution:service+(mismatch ? " selector misses pods" : " has matching pods")});
      if (mismatch) return call("set_service_selector",{namespace,service,selector:data.pod_labels});
      return call("submit_stage",{stage:task.stage,solution:""});
    }
    if (input.suite === "cloud-opsbench") {
      if (!last) return call("GetAlerts");
      if (last.toolName==="GetAlerts" && /No active/i.test(last.content[0].text)) {
        const content = messages.find(m=>m.role==="user").content;
        const text = typeof content==="string" ? content : content.map(x=>x.text).join(" ");
        const namespace = text.match(/Namespace: ([a-z0-9-]+)/)?.[1];
        if (namespace) return call("GetResources",{resource_type:"pods",namespace});
      }
      return call("submit",{diagnosis:"Insufficient evidence to establish the root cause from the available observations."});
    }
    return done();
  }
  if (!last) return call("diagnose");
  if (last.toolName === "submit") {
    return last.isError ? call("probe") : fauxAssistantMessage("done");
  }
  const { read_service, read_backend } = JSON.parse(results[0].content[0].text);
  if (!read_service || !read_backend) return fauxAssistantMessage("Missing port observation");
  const mismatch = read_service.targetPort !== read_backend.listenPort;
  if (last.toolName === "diagnose" && mismatch) {
    return call("set_target_port", { port: read_backend.listenPort });
  }
  return call("submit", { diagnosis: mismatch ? "target_port" : "healthy" });
}

export default function (pi) {
  const model = {
    id: "scripted", name: "Scripted", input: ["text"], reasoning: false,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: 128000, maxTokens: 4096,
  };
  const faux = createFauxCore({ api: "fixture", provider: "fixture", models: [model] });
  faux.setResponses(Array(20).fill(next));
  pi.registerProvider("fixture", {
    api: faux.api, apiKey: "offline-fixture", baseUrl: "http://localhost:0",
    streamSimple: faux.streamSimple, models: [model],
  });
}

const $ = (id) => document.getElementById(id);

const EXAMPLES = {
  summarizer: {
    task: "Summarize this for a busy manager.",
    data: "Paste any text here (up to 12,000 characters).",
  },
  planner: { task: "Plan a short checklist for reviewing a small software project." },
  analyst: {
    task: "Which region has the highest total revenue, and what is the average order value per region?",
    data: "order_id,region,revenue\n1,North,120.50\n2,South,80.00\n3,North,200.00\n4,East,55.25\n5,South,130.75\n6,East,99.99",
  },
};
const EGRESS_TEXT = {
  "openai-only": "egress: api.openai.com chat completions only",
  "no-network": "egress: none (no network)",
};
let agents = [];

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function selectedAgent() {
  const name = document.querySelector('input[name="agent"]:checked')?.value;
  return agents.find((a) => a.name === name);
}

function showAgent(agent, fillExample) {
  const info = $("agent-info");
  info.replaceChildren();
  info.append(el("p", agent.description));
  const sizes = el("ul");
  for (const s of agent.sandboxes) {
    sizes.append(el("li", `${s.role}: ${s.cpu_cores} vCPU, ${s.memory_gib} GiB · ${EGRESS_TEXT[s.egress] || s.egress}`));
  }
  info.append(el("p", `Limits: ${agent.timeout_seconds} s, ${agent.max_total_tokens.toLocaleString()} tokens, counts as ${agent.weight} run unit(s).`, "muted"));
  info.append(el("strong", "Sandboxes"), sizes);
  const policy = el("details");
  policy.append(el("summary", "Security policy"));
  const list = el("ul");
  for (const rule of agent.security) list.append(el("li", rule));
  policy.append(list);
  info.append(policy);

  $("data-field").hidden = !agent.accepts_data;
  $("data").maxLength = agent.max_data_chars || 0;
  $("data").required = agent.name === "analyst";
  $("data-label").textContent = agent.name === "analyst" ? "CSV data (required)" : "Text to summarize (optional)";
  if (fillExample) {
    const example = EXAMPLES[agent.name] || {};
    $("task").value = example.task || $("task").value;
    $("data").value = agent.name === "analyst" ? example.data : "";
    $("data").placeholder = example.data || "";
  }
}

async function loadAgents() {
  const response = await fetch("/api/agents");
  if (response.status === 401) {
    window.location.href = "/login";
    return;
  }
  agents = await response.json();
  const box = $("agents");
  for (const agent of agents) {
    const label = el("label", undefined, "agent-option");
    const input = el("input");
    input.type = "radio";
    input.name = "agent";
    input.value = agent.name;
    input.checked = agent.name === "planner";
    input.addEventListener("change", () => showAgent(agent, true));
    label.append(input, ` ${agent.title} `, el("span", agent.tier, `tier tier-${agent.tier}`));
    box.append(label);
  }
  showAgent(selectedAgent(), false);
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const agent = selectedAgent();
  $("run").disabled = true;
  $("results").hidden = true;
  $("status").textContent = `Running ${agent.title}...`;
  try {
    const body = { task: $("task").value, agent: agent.name };
    if (agent.accepts_data && $("data").value.trim()) body.data = $("data").value;
    const response = await fetch("/api/agents/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (response.status === 401) {
      window.location.href = "/login";
      return;
    }
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(typeof payload.detail === "string" ? payload.detail : "Request failed.");
    }
    $("plan").textContent = payload.plan.map((s, i) => `${i + 1}. ${s}`).join("\n");
    $("worker").textContent = payload.results.map((r) => `── ${r.step}\n${r.output}`).join("\n\n");
    $("sandbox-id").textContent = (payload.sandbox_ids || [payload.sandbox_id]).join(", ");
    $("tokens").textContent = (payload.usage || {}).total_tokens ?? "?";
    $("review-title").textContent = agent.name === "analyst" ? "Answer" : "Review";
    $("review").textContent = payload.review;
    $("review-section").hidden = !payload.review;
    $("results").hidden = false;
    $("status").textContent = "Done.";
  } catch (error) {
    $("status").textContent = error.message || "The agent run failed.";
  } finally {
    $("run").disabled = false;
  }
});

loadAgents().catch(() => {
  $("status").textContent = "Could not load the agent list.";
});

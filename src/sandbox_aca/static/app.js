const $ = (id) => document.getElementById(id);

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("run").disabled = true;
  $("results").hidden = true;
  $("status").textContent = "Running agents...";
  try {
    const response = await fetch("/api/agents/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task: $("task").value }),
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
    $("worker").textContent = payload.results
      .map((r, i) => `${i + 1}. ${r.step}\n${r.output}`)
      .join("\n\n");
    $("sandbox-id").textContent = payload.sandbox_id;
    $("tokens").textContent = (payload.usage || {}).total_tokens ?? "?";
    $("review").textContent = payload.review;
    $("results").hidden = false;
    $("status").textContent = "Done.";
  } catch (error) {
    $("status").textContent = error.message || "The agent workflow failed.";
  } finally {
    $("run").disabled = false;
  }
});

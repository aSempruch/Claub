// Drives a Claub fake from outside the app: the API with the bearer token, and /_test. Used to
// seed the demo and by the browser tests.
export class Control {
  constructor(url = "http://127.0.0.1:9421", token = "dev-token") {
    this.url = url;
    this.token = token;
  }

  async call(method, path, body) {
    const test = path.startsWith("/_test");
    const r = await fetch(this.url + (test ? path : "/app/v2" + path), {
      method,
      headers: { "Content-Type": "application/json", "X-Claub-Client": "seed/1", ...(test ? {} : { Authorization: `Bearer ${this.token}` }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await r.text();
    if (!r.ok) throw new Error(`${method} ${path}: ${r.status} ${text}`);
    return text ? JSON.parse(text) : null;
  }
  get(path) { return this.call("GET", path); }
  post(path, body = {}) { return this.call("POST", path, body); }
  patch(path, body) { return this.call("PATCH", path, body); }

  reset(body = {}) { return this.post("/_test/reset", body); }
  async topics() { return (await this.get("/topics")).topics; }
  async topicByTitle(title) { return (await this.topics()).find((t) => t.title === title); }
  async root() { return (await this.topics()).find((t) => t.root); }
  /** The next routing decision of POST /route. */
  route(decision) { return this.post("/_test/route", decision); }
  /** A machine (2.15): only claub.yaml makes one on a real server. */
  machine(name, title) { return this.post("/_test/machine", { name, title }); }
  createTopic(parentId, title, settings = {}) { return this.post("/topics", { parent_id: parentId, title, settings }); }
  /** A topic's TOPIC.md, replaced whatever it was (If-Match the etag just read). */
  async putInstructions(topicId, text) {
    const url = `${this.url}/app/v2/topics/${topicId}/instructions`;
    const headers = { Authorization: `Bearer ${this.token}`, "X-Claub-Client": "seed/1" };
    const now = await fetch(url, { headers });
    const r = await fetch(url, { method: "PUT", headers: { ...headers, "If-Match": now.headers.get("etag") ?? '""', "Content-Type": "text/markdown" }, body: text });
    if (!r.ok) throw new Error(`PUT instructions: ${r.status} ${await r.text()}`);
  }
  usage(fiveHour, sevenDay, providers) { return this.post("/_test/usage", { five_hour: fiveHour, seven_day: sevenDay, ...(providers ? { providers } : {}) }); }
  /** What a background task shows while it runs (2.51); the rest of the view is empty. */
  backgroundView(conversationId, taskId, view) {
    return this.post("/_test/background_view", { conversation_id: conversationId, task_id: taskId, view: { status: null, items: [], running: [], output: null, lines: [], ...view } });
  }
  background(conversationId, tasks) { return this.post("/_test/background", { conversation_id: conversationId, tasks }); }
  pinnedLinks(conversationId, links) { return this.post("/_test/pinned_links", { conversation_id: conversationId, links }); }
  continuation(conversationId, continuation) { return this.post("/_test/continuation", { conversation_id: conversationId, continuation }); }
  context(conversationId, contextPct, model) { return this.post("/_test/context", { conversation_id: conversationId, context_pct: contextPct, model }); }
  /** The conversation's agent asks for a secret (2.18): a pending `secret` notice. */
  secret(conversationId, label, reason, timeoutS, otherIdentity) { return this.post("/_test/secret", { conversation_id: conversationId, label, reason, ...(timeoutS ? { timeout_s: timeoutS } : {}), ...(otherIdentity ? { other_identity: true } : {}) }); }
  /** A secret request as it is now, with the value the user gave (the fake only). */
  secretOf(id) { return this.get(`/_test/secret/${id}`); }
  /** The conversation's agent starts a subagent (2.35): a `subagent` notice whose card runs; `status` and `reply` move it on. */
  subagent(conversationId, description, prompt, extra = {}) { return this.post("/_test/subagent", { conversation_id: conversationId, description, prompt, ...extra }); }
  /** A subagent's card moves on (2.35): `{status?, reply?}`. */
  subagentUpdate(id, update) { return this.post(`/_test/subagent/${id}`, update); }
  advance(seconds) { return this.post("/_test/clock", { advance_s: seconds }); }
  script(conversationId, turns) { return this.post("/_test/script", { conversation_id: conversationId, turns }); }

  async idle(conversationId) {
    for (let i = 0; i < 200; i++) {
      const c = await this.get(`/conversations/${conversationId}`);
      if (c.run === "idle") return c;
      await new Promise((r) => setTimeout(r, 25));
    }
    throw new Error("the turn did not end");
  }

  /** A conversation Alan started: his message, then the agent's scripted reply. */
  async chat(topicId, text, reply, opts = {}) {
    await this.script(null, [{ outcome: opts.fail ? "fail" : "reply", text: reply, run_s: 0.02, activity: opts.activity ?? [{ tool: "Read", detail: "notes/index.md" }] }]);
    const made = await this.post("/conversations", { topic_id: topicId, client_id: crypto.randomUUID(), text, attachments: [], mode: "chat" });
    let conv = await this.idle(made.conversation.id);
    if (opts.title) conv = await this.patch(`/conversations/${conv.id}`, { title: opts.title });
    if (opts.read !== false && conv.last_message) conv = await this.post(`/conversations/${conv.id}/read`, { through: conv.last_message.id });
    return conv;
  }

  /** Another exchange in a conversation. */
  async say(conversationId, text, reply, opts = {}) {
    await this.script(conversationId, [{ outcome: "reply", text: reply, run_s: 0.02, activity: opts.activity ?? [{ tool: "Read", detail: "notes/index.md" }] }]);
    await this.post(`/conversations/${conversationId}/messages`, { client_id: crypto.randomUUID(), text, attachments: [] });
    const conv = await this.idle(conversationId);
    if (opts.read !== false && conv.last_message) return this.post(`/conversations/${conv.id}/read`, { through: conv.last_message.id });
    return conv;
  }

  /** Output the agent sends unasked (a schedule's report). */
  async report(topicId, text, opts = {}) {
    const r = await this.post("/_test/agent_message", { topic_id: topicId, text, origin: opts.origin ?? "schedule", ...(opts.schedule_id ? { schedule_id: opts.schedule_id } : {}) });
    if (opts.title) await this.patch(`/conversations/${r.conversation.id}`, { title: opts.title });
    return r.conversation;
  }
}

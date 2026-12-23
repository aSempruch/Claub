// A topic's details, beside Home when asked for (the topic menu's Details, Space t d): the topic's path,
// its child topics, all its conversations (older ones and the trash paged in), its schedules.
import { conversationMark } from "../model/tree.ts";
import { ago, due } from "../model/fmt.ts";
import { useApp, useTick } from "./hooks.ts";
import { TopicRow, TreeConvRow, conversationMenu, topicMenu } from "./Home.tsx";
import { Back, Clock, Compose, Lock, More, Phone, Pin, Plus, Sliders } from "./icons.tsx";
import { DeployChip, FilterLine, IconButton, MarkCell, MarkGlyph, PathText, RowShell, SectionLabel, Glyph, glyphOf, numbering } from "./parts.tsx";

export function TopicPane() {
  const app = useApp();
  useTick(30000);
  const id = app.shownTopicId();
  const topic = app.tree.topic(id);
  const rows = app.topicRows();
  const n = numbering(app, "topic");
  const now = app.store.serverNow();
  const path = id ? app.tree.path(id) : [];
  if (!topic) {
    return (
      <section class={"pane topicpane empty" + (app.pane === "topic" ? " focused" : "")} data-pane="topic" aria-label="Topic">
        <header class="panehead">
          {!app.wide && <IconButton label="Back" class="back" onClick={() => app.goBack()}><Back /></IconButton>}
          <h2 class="dim">No topic open</h2>
        </header>
        <div class="placeholder">
          <p>Enter on a topic, or a click on its title, opens it here.</p>
          {app.can("route") && <p class="meta">Space a asks without choosing a topic</p>}
        </div>
      </section>
    );
  }
  return (
    <section class={"pane topicpane" + (app.pane === "topic" ? " focused" : "")} data-pane="topic" aria-label="Topic">
      <header class="panehead">
        <IconButton label={app.wide ? "Close the details" : "Back"} class="back" onClick={() => app.closeDetails()}><Back /></IconButton>
        <div class="headpath">
          {path.length > 1 && <PathText path={path.slice(0, -1)} onOpen={(t) => app.showTopic(t)} />}
          {path.length > 1 && <span class="sep"> › </span>}
          <h2><Glyph {...glyphOf(topic)} />{topic.title}</h2>
          {topic.locked && <span class="glyph"><Lock /></span>}
          {topic.pinned && <span class="glyph"><Pin /></span>}
          {topic.state === "closed" && <span class="chip">closed</span>}
        </div>
        <span class="grow" />
        <IconButton label="New conversation (Space c n)" onClick={() => app.draftConversation(topic.id)}><Compose size={16} /></IconButton>
        {/* A phone has no room for these two beside the topic's name; its menu has both. */}
        {app.wide && app.canCall({ topicId: topic.id }) && (
          <IconButton label="Call (Space v v) · hold to pick its model" onClick={() => app.act("call", null, { topicId: topic.id })} onHold={() => app.act("call-voice-model", null, { topicId: topic.id })}><Phone size={16} /></IconButton>
        )}
        {app.wide && <IconButton label="Topic settings (Space t s)" onClick={() => app.act("topic-settings", null, { topicId: topic.id })}><Sliders size={16} /></IconButton>}
        <IconButton label="Topic menu" onClick={(e) => topicMenu(app, e, topic.id)}><More size={16} /></IconButton>
      </header>
      <div class="scroller" data-scroller role="listbox" aria-label="Topic">
        {rows.map((row) => {
          switch (row.kind) {
            case "header": return <SectionLabel key={row.key} label={row.label} count={row.count} />;
            case "topic": return <TopicRow key={row.key} app={app} pane="topic" row={row} n={n} />;
            case "conv": {
              if (row.where === "tree") return <TreeConvRow key={row.key} app={app} pane="topic" row={row} n={n} />;
              const c = row.conv;
              const m = conversationMark(c);
              return (
                <RowShell key={row.key} app={app} pane="topic" rowKey={row.key} n={n}
                  class={"listconv" + (c.live ? "" : " older") + (app.convId === c.id ? " open" : "")} onMenu={(e) => conversationMenu(app, e, c.id)}>
                  <span class="lead"><MarkGlyph mark={m.mark === "waiting" ? "none" : m.mark} /></span>
                  <span class="title">{c.title}</span>
                  <DeployChip app={app} c={c} />
                  {c.pinned && <span class="glyph"><Pin /></span>}
                  {c.closed && <span class="chip">closed</span>}
                  {c.trashed_at !== null && <span class="chip">trash</span>}
                  {m.mark === "waiting" ? <MarkCell info={m} app={app} /> : <span class="markcell"><span class="meta">{m.mark === "running" ? (m.queued ? "queued" : "now") : ago(c.last_activity_at, now)}</span></span>}
                </RowShell>
              );
            }
            case "schedule": {
              const s = row.schedule;
              return (
                <RowShell key={row.key} app={app} pane="topic" rowKey={row.key} n={n} class="two schedule">
                  <span class="lead">{s.state === "active" && <span class="mark waiting"><Clock size={13} /></span>}</span>
                  <div class="lines">
                    <div class="line1"><span class="title">{s.prompt}</span>
                      {s.state === "paused" ? <span class="chip">paused</span> : s.next_fire_at !== null && <span class="meta">next {due(s.next_fire_at, now, app.store.skew)}</span>}
                    </div>
                    <div class="line2"><span class="meta">{s.summary}</span></div>
                  </div>
                </RowShell>
              );
            }
            case "action":
              return (
                <RowShell key={row.key} app={app} pane="topic" rowKey={row.key} n={n} class={"action " + row.action}>
                  <span class="lead">{row.action === "new-conversation" && <Plus size={14} />}</span>
                  <span class="title">{row.label}</span>
                </RowShell>
              );
            default: return null;
          }
        })}
      </div>
      <FilterLine app={app} pane="topic" />
    </section>
  );
}

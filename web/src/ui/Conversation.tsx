// The Conversation pane: composes the header, strips, message list and composer.
import { useEffect } from "preact/hooks";
import { BackgroundStrip } from "./BackgroundStrip.tsx";
import { ConversationHeader, RoutedLine } from "./ConversationHeader.tsx";
import { DraftOwn } from "./DraftOwn.tsx";
import { useApp } from "./hooks.ts";
import { canDrop, MessageBox } from "./MessageBox.tsx";
import { MessageList } from "./MessageList.tsx";
import { FilterLine } from "./parts.tsx";
import { PinnedLinks } from "./PinnedLinks.tsx";
import { SecretDock } from "./Secret.tsx";

export function ConversationPane() {
  const app = useApp();
  const id = app.convId;

  useEffect(() => {
    app.sawConversation();
  });
  useEffect(() => {
    const saw = () => app.sawConversation();
    window.addEventListener("focus", saw);
    document.addEventListener("visibilitychange", saw);
    return () => {
      window.removeEventListener("focus", saw);
      document.removeEventListener("visibilitychange", saw);
    };
  }, [app]);

  if (!id) {
    return (
      <section class="pane conv empty" data-pane="conv" aria-label="Conversation">
        <div class="placeholder">
          <p>No conversation open.</p>
          <p class="meta">Enter opens the row under the cursor · Space shows every key</p>
        </div>
      </section>
    );
  }
  const conv = app.conversation(id);
  const pending = id.startsWith("new:") ? app.store.outbox.find((o) => o.client_id === id.slice(4)) : undefined;

  return (
    <section class={"pane conv" + (app.pane === "conv" ? " focused" : "")} data-pane="conv" aria-label="Conversation"
      onDragOver={(e) => { if (canDrop(app, id, e)) e.preventDefault(); }}
      onDrop={(e) => {
        if (!canDrop(app, id, e) || !e.dataTransfer?.files.length) return;
        e.preventDefault();
        app.attaching.add(id, e.dataTransfer.files);
        app.wantBox = true;
      }}>
      <ConversationHeader app={app} id={id} conv={conv} pending={pending} />
      {conv && <RoutedLine app={app} convId={conv.id} />}
      {conv && <PinnedLinks app={app} conv={conv} />}
      <MessageList app={app} id={id} conv={conv} hasPending={!!pending} />
      <FilterLine app={app} pane="conv" />
      <div class="thread boxwrap">
        {id.startsWith("draft:") && <DraftOwn app={app} draftId={id} />}
        <BackgroundStrip app={app} conv={conv} />
        <SecretDock app={app} convId={id} />
        <MessageBox app={app} convId={id} />
      </div>
    </section>
  );
}

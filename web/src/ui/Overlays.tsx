// Overlay dispatcher: renders whichever dialog or menu is currently open over the panes.
import type { App } from "./app.ts";
import { ImageViewer } from "./ImageViewer.tsx";
import { Instructions } from "./Instructions.tsx";
import { Menu } from "./Menu.tsx";
import { ModelEffort } from "./ModelEffort.tsx";
import { NotSent } from "./NotSent.tsx";
import { Prompt } from "./Prompt.tsx";
import { Settings } from "./Settings.tsx";
import { SubagentTranscriptView } from "./Subagent.tsx";
import { TopicLog } from "./TopicLog.tsx";
import { TopicSettings } from "./TopicSettings.tsx";
import { VoiceModel } from "./VoiceModel.tsx";

export function Overlays(props: { app: App }) {
  const o = props.app.overlay;
  if (!o) return null;
  switch (o.kind) {
    case "prompt": return <Prompt key={o.title} overlay={o} />;
    case "menu": return <Menu overlay={o} />;
    case "topic-settings": return <TopicSettings topicId={o.topicId} />;
    case "model-effort": return <ModelEffort convId={o.convId} />;
    case "voice-model": return <VoiceModel target={o.target} call={o.call} />;
    case "topic-log": return <TopicLog topicId={o.topicId} />;
    case "instructions": return <Instructions topicId={o.topicId} />;
    case "settings": return <Settings />;
    case "not-sent": return <NotSent />;
    case "image": return <ImageViewer name={o.name} url={o.url} />;
    case "subagent": return <SubagentTranscriptView key={o.subagentId} convId={o.convId} subagentId={o.subagentId} />;
    default: return null;
  }
}

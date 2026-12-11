// The few glyphs the app draws: thin strokes, as on the phone.
import type { JSX } from "preact";

function Svg(props: { size?: number; children: JSX.Element | JSX.Element[]; class?: string }) {
  const s = props.size ?? 16;
  return (
    <svg class={props.class} width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      {props.children}
    </svg>
  );
}

export const Chevron = (p: { open: boolean; size?: number }) => (
  <Svg size={p.size ?? 14} class={"chevron" + (p.open ? " open" : "")}><path d="m9 6 6 6-6 6" /></Svg>
);
export const ChevronUp = (p: { size?: number }) => <Svg size={p.size ?? 18}><path d="m6 15 6-6 6 6" /></Svg>;
export const Search = (p: { size?: number }) => <Svg size={p.size}><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></Svg>;
export const Sliders = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M4 7h10M18 7h2M4 17h2M10 17h10" /><circle cx="16" cy="7" r="2" /><circle cx="8" cy="17" r="2" /></Svg>
);
export const Pin = (p: { size?: number }) => <Svg size={p.size ?? 12}><path d="M12 17v5M9 3h6l-1 6 3 4H7l3-4z" /></Svg>;
export const Lock = (p: { size?: number }) => <Svg size={p.size ?? 12}><rect x="5" y="11" width="14" height="9" rx="2" /><path d="M8 11V8a4 4 0 0 1 8 0v3" /></Svg>;
export const Clock = (p: { size?: number }) => <Svg size={p.size ?? 12}><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></Svg>;
/** Woken after a restart (Lucide rotate-cw). */
export const Restart = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" /><path d="M21 3v5h-5" /></Svg>
);
/** Context compacted (Lucide fold-vertical's arrows). */
export const Fold = (p: { size?: number }) => (
  <Svg size={p.size ?? 14}><path d="M12 22v-6M12 8V2" /><path d="m15 19-3-3-3 3" /><path d="m15 5-3 3-3-3" /></Svg>
);
export const Plus = (p: { size?: number }) => <Svg size={p.size}><path d="M12 5v14M5 12h14" /></Svg>;
export const Back = (p: { size?: number }) => <Svg size={p.size ?? 18}><path d="m15 6-6 6 6 6" /></Svg>;
export const More = (p: { size?: number }) => (
  <Svg size={p.size}><circle cx="5" cy="12" r="1" /><circle cx="12" cy="12" r="1" /><circle cx="19" cy="12" r="1" /></Svg>
);
export const Compose = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M12 20H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h7" /><path d="m14.5 13.5-4 1 1-4L19 3l3 3z" /></Svg>
);
export const Paperclip = (p: { size?: number }) => (
  <Svg size={p.size}><path d="m21 11-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8L13.2 3.2a3.7 3.7 0 0 1 5.2 5.2l-8.6 8.6a1.8 1.8 0 0 1-2.6-2.6L15 6.6" /></Svg>
);
export const Send = (p: { size?: number }) => <Svg size={p.size}><path d="M12 19V5M6 11l6-6 6 6" /></Svg>;
export const Phone = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2" /></Svg>
);
export const HangUp = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M3 15.5v-2a2 2 0 0 1 1.3-1.9 21 21 0 0 1 15.4 0 2 2 0 0 1 1.3 1.9v2a1.5 1.5 0 0 1-1.8 1.5l-3-.6a1.5 1.5 0 0 1-1.2-1.4V13a14 14 0 0 0-6 0v2a1.5 1.5 0 0 1-1.2 1.4l-3 .6A1.5 1.5 0 0 1 3 15.5" /></Svg>
);
export const Mic = (p: { size?: number }) => (
  <Svg size={p.size}><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3" /></Svg>
);
export const MicOff = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M15 9.5V6a3 3 0 0 0-5.7-1.3M9 9v2a3 3 0 0 0 4.8 2.4M5 11a7 7 0 0 0 11.5 5.4M19 11a7 7 0 0 1-.7 3M12 18v3M3 3l18 18" /></Svg>
);
export const Keyboard = (p: { size?: number }) => (
  <Svg size={p.size}><rect x="2" y="6" width="20" height="12" rx="2" /><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10" /></Svg>
);
export const Terminal = (p: { size?: number }) => <Svg size={p.size}><path d="m4 17 6-6-6-6" /><path d="M12 19h8" /></Svg>;
export const FileDoc = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><path d="M14 2v6h6" /></Svg>
);
export const EditIcon = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><path d="M12 20h9" /><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z" /></Svg>
);
export const Plug = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><path d="M12 22v-5M9 8V2M15 8V2M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8z" /></Svg>
);
/** A host elsewhere: a remote-workspace call's badge. */
export const Server = (p: { size?: number }) => (
  <Svg size={p.size ?? 10}><rect x="3" y="4" width="18" height="7" rx="2" /><rect x="3" y="13" width="18" height="7" rx="2" /><path d="M7 7.5h.01M7 16.5h.01" /></Svg>
);
export const Globe = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3a13 13 0 0 1 0 18M12 3a13 13 0 0 0 0 18" /></Svg>
);
export const Layers = (p: { size?: number }) => (
  <Svg size={p.size ?? 13}><path d="M12 2 2 7l10 5 10-5-10-5Z" /><path d="m2 17 10 5 10-5M2 12l10 5 10-5" /></Svg>
);
/** Four-point working spark for the live turn frontier; gradient when active, muted when queued. */
export const Spark = (p: { size?: number; queued?: boolean }) => {
  const s = p.size ?? 14;
  return (
    <svg class={"spark" + (p.queued ? " queued" : "")} width={s} height={s} viewBox="0 0 24 24" aria-hidden="true">
      {!p.queued && (
        <defs>
          <linearGradient id="claub-live-spark" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stop-color="#7c83ff" />
            <stop offset="50%" stop-color="#b57cff" />
            <stop offset="100%" stop-color="#ff7cc8" />
          </linearGradient>
        </defs>
      )}
      <path fill={p.queued ? "currentColor" : "url(#claub-live-spark)"} d="M12 1.5c.4 6.2 4.3 10.1 10.5 10.5-6.2.4-10.1 4.3-10.5 10.5-.4-6.2-4.3-10.1-10.5-10.5C7.7 11.6 11.6 7.7 12 1.5z" />
    </svg>
  );
};
export const Agents = (p: { size?: number }) => (
  <Svg size={p.size}><circle cx="9" cy="8" r="3.5" /><path d="M2.5 20a6.5 6.5 0 0 1 13 0" /><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18.5 14.4A6.5 6.5 0 0 1 21.5 20" /></Svg>
);
/** Show what is typed (Lucide eye) and hide it again (eye-off). */
export const Eye = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12" /><circle cx="12" cy="12" r="3" /></Svg>
);
export const EyeOff = (p: { size?: number }) => (
  <Svg size={p.size}><path d="M10.7 5.1A10 10 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-2.2 3.1M6.6 6.6A17 17 0 0 0 2 12s3.6 7 10 7a9.7 9.7 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2M2 2l20 20" /></Svg>
);

/** Subscription providers' marks for the usage meter, filled in the text color (grayscale): Claude's starburst and
 *  Gemini's four-pointed star, drawn for this 24px box. */
const PROVIDER_MARKS: Record<string, string> = {
  claude: "M11.93 12.55L21.95 14.28A1.05 1.05 0 0 0 22.20 12.19L12.07 11.45ZM11.67 12.44L18.20 17.98A1.05 1.05 0 0 0 19.46 16.31L12.33 11.56ZM11.49 12.21L14.84 21.39A1.05 1.05 0 0 0 16.78 20.56L12.51 11.79ZM11.45 11.93L9.96 19.96A1.05 1.05 0 0 0 12.05 20.22L12.55 12.07ZM11.56 11.67L5.17 19.31A1.05 1.05 0 0 0 6.85 20.58L12.44 12.33ZM11.79 11.49L3.54 14.45A1.05 1.05 0 0 0 4.36 16.39L12.21 12.51ZM12.07 11.45L2.65 9.79A1.05 1.05 0 0 0 2.39 11.88L11.93 12.55ZM12.33 11.56L6.28 6.38A1.05 1.05 0 0 0 5.02 8.05L11.67 12.44ZM12.51 11.79L9.00 2.25A1.05 1.05 0 0 0 7.07 3.07L11.49 12.21ZM12.55 12.07L14.08 3.64A1.05 1.05 0 0 0 12.00 3.39L11.45 11.93ZM12.44 12.33L18.47 5.16A1.05 1.05 0 0 0 16.79 3.90L11.56 11.67ZM12.21 12.51L20.10 9.70A1.05 1.05 0 0 0 19.28 7.77L11.79 11.49Z",
  gemini: "M12 1C12 7.08 16.92 12 23 12C16.92 12 12 16.92 12 23C12 16.92 7.08 12 1 12C7.08 12 12 7.08 12 1Z",
};
export const hasProviderMark = (key: string): boolean => key in PROVIDER_MARKS;
export const ProviderMark = (p: { provider: string; size?: number }) => {
  const s = p.size ?? 12;
  return (
    <svg class="providermark" width={s} height={s} viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <path d={PROVIDER_MARKS[p.provider]} />
    </svg>
  );
};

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

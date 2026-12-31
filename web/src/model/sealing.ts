// Seals the value given to a secret request on this device (2.54; protocol/v2/README.md, "Sealed secrets"):
// it is encrypted to the request's one-time key, so only Claub's own process reads it, not whatever carries it.
// The server's lasting key vouches for that one-time key. This browser remembers it at the first answer and
// seals nothing to another until the user accepts it.
import type { SealedSecret, SecretRequest } from "@protocol";

const SCHEME = "claub-secret-v1";
const PINNED = "claub.secretKey";
const P256 = { name: "ECDH", namedCurve: "P-256" } as const;

/** Why a value was not sealed, in words for the card. Nothing was sent. */
export class SealError extends Error {}

const bytes = (text: string) => new TextEncoder().encode(text);

function b64(raw: Uint8Array): string {
  return btoa(String.fromCharCode(...raw)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function unb64(text: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(text.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));
}

/** The server key this browser trusts, or null before the first answer (or where it cannot keep one). */
export function trustedKey(): string | null {
  try {
    return globalThis.localStorage?.getItem(PINNED) ?? null;
  } catch {
    return null;
  }
}

export function trustKey(identity: string): void {
  try {
    globalThis.localStorage?.setItem(PINNED, identity);
  } catch {
    // Nowhere to keep it: the next request's key is taken as the first one.
  }
}

/** Whether *request* is vouched for by another key than the one this browser trusts. */
export function keyChanged(request: SecretRequest): boolean {
  const known = trustedKey();
  return known !== null && !!request.seal && request.seal.identity !== known;
}

/** A server key as the user compares it: the start of its SHA-256, in groups of four. */
export async function fingerprint(identity: string): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", unb64(identity)));
  return [0, 2, 4, 6].map((i) => [digest[i], digest[i + 1]].map((b) => b.toString(16).padStart(2, "0")).join("")).join(" ");
}

async function vouched(request: SecretRequest): Promise<boolean> {
  const seal = request.seal!;
  try {
    const identity = await crypto.subtle.importKey("raw", unb64(seal.identity), { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
    const signed = bytes([SCHEME, request.id, request.label, request.reason, seal.key].join("\n"));
    return await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, identity, unb64(seal.signature), signed);
  } catch {
    return false;
  }
}

/** *value* encrypted for *request*, whose server key is trusted from now on; `SealError` when it must not be sent. */
export async function sealSecret(request: SecretRequest, value: string): Promise<SealedSecret> {
  const seal = request.seal;
  if (!seal) throw new SealError("Not sent: Claub gave no key to encrypt it with.");
  if (!globalThis.crypto?.subtle) throw new SealError("Not sent: this page cannot encrypt it. Open Claub over https.");
  if (keyChanged(request)) throw new SealError("Not sent: Claub's key has changed.");
  if (!(await vouched(request))) throw new SealError("Not sent: the request's key is not Claub's.");
  const mine = await crypto.subtle.generateKey(P256, false, ["deriveBits"]);
  const key = b64(new Uint8Array(await crypto.subtle.exportKey("raw", mine.publicKey)));
  const theirs = await crypto.subtle.importKey("raw", unb64(seal.key), P256, false, []);
  const shared = await crypto.subtle.deriveBits({ name: "ECDH", public: theirs }, mine.privateKey, 256);
  const info = bytes([SCHEME, request.id, seal.key, key].join("\n"));
  const okm = await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt: new Uint8Array(0), info },
    await crypto.subtle.importKey("raw", shared, "HKDF", false, ["deriveBits"]), 44 * 8);
  const aes = await crypto.subtle.importKey("raw", okm.slice(0, 32), "AES-GCM", false, ["encrypt"]);
  const plain = bytes(value);
  const padded = new Uint8Array(Math.ceil((plain.length + 1) / 256) * 256);
  padded.set(plain);
  padded[plain.length] = 0x80;
  const box = await crypto.subtle.encrypt({ name: "AES-GCM", iv: okm.slice(32), additionalData: bytes(request.id) }, aes, padded);
  trustKey(seal.identity);
  return { key, box: b64(new Uint8Array(box)) };
}

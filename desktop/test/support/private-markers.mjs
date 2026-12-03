import { createHash } from "node:crypto";
import markers from "./private-markers.json" with { type: "json" };

// Keep the comparison substring-based without publishing the private dictionary.
export function containsPrivateMarker(text, key) {
  const { prefix, length, sha256 } = markers[key];
  const folded = text.toLowerCase();
  for (let at = folded.indexOf(prefix); at !== -1; at = folded.indexOf(prefix, at + 1)) {
    const candidate = folded.slice(at, at + length);
    if (createHash("sha256").update(candidate).digest("hex") === sha256) return true;
  }
  return false;
}

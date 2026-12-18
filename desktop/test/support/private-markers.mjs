import { createHash } from "node:crypto";
import markers from "./private-markers.json" with { type: "json" };

const ASCII_WORD = /[a-z0-9]/;

// Compare digests without publishing the private dictionary. Substring match, except that a
// whole_word marker only counts when no ASCII letter or digit touches either end.
export function containsPrivateMarker(text, key, marker = markers[key]) {
  const { prefix, length, sha256, whole_word: wholeWord } = marker;
  const folded = text.toLowerCase();
  for (let at = folded.indexOf(prefix); at !== -1; at = folded.indexOf(prefix, at + 1)) {
    const candidate = folded.slice(at, at + length);
    if (createHash("sha256").update(candidate).digest("hex") !== sha256) continue;
    if (!wholeWord || !(ASCII_WORD.test(folded[at - 1] ?? "") || ASCII_WORD.test(folded[at + length] ?? ""))) return true;
  }
  return false;
}

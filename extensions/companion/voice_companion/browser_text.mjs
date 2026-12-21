// Match browser_text.py without breaking UTF-16 surrogate pairs.
export const TITLE_LIMIT = 512;

export function titlePreview(value) {
  if (value.length <= TITLE_LIMIT) return value;
  const head = Array.from(value.slice(0, TITLE_LIMIT * 2));
  if (head.length <= TITLE_LIMIT && value.length <= TITLE_LIMIT * 2) return value;
  const suffix = TITLE_LIMIT - 320 - 1;
  const tail = Array.from(value.slice(-2 * suffix));
  return head.slice(0, 320).join("") + "…" + tail.slice(-suffix).join("");
}

export function validQuery(value) {
  if (typeof value !== "string" || !value || value.length > 1024 ||
      Array.from(value).length > 512 || value.trim() !== value) return false;
  const text = value.normalize("NFKC");
  const words = text.replace(/(?<=[0-9])\.(?=[0-9])|\.{2,}|\.(?= |$)/gu, " ");
  return /[\p{L}\p{N}]/u.test(text) &&
    !/[^\p{L}\p{M}\p{N} ·.+#:_'"‘’“”«»′?!¿¡,;()\[\]&—–、。「」『』《》【】-]/u.test(text) &&
    !words.includes(".") && !/(?<=[a-zA-Z0-9])。(?=[a-zA-Z0-9])/u.test(words);
}

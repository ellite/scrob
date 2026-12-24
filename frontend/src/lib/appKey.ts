// App key of a self-hosted Nuvio / ARVIO backend on a connection card (#414).
// One place decides what a sign-in or test request and the PATCH that saves
// its result send, so a key typed (or marked for removal) before Test or
// "sign in again" is neither lost nor overridden by the stored one.

export interface CardAppKey {
  /** What the user typed into the card's App key field (may be blank). */
  typed: string;
  /** "Remove saved key" is ticked: use no connection key at all. */
  remove: boolean;
  /** The card's connection, whose stored key the backend may use. */
  connectionId: number | null;
}

/** Extra fields for nuvio-login / test-nuvio / arvio-login / test-arvio. */
export function appKeyRequestFields({ typed, remove, connectionId }: CardAppKey): Record<string, string | number> {
  if (remove) return {};
  const key = typed.trim();
  if (key) return { app_key: key };
  return connectionId != null ? { connection_id: connectionId } : {};
}

/** Extra fields for PATCH /auth/connections/{id}: replace, clear, or keep. */
export function appKeyPatchFields({ typed, remove }: CardAppKey): Record<string, string | null> {
  if (remove) return { app_key: null };
  const key = typed.trim();
  return key ? { app_key: key } : {};
}

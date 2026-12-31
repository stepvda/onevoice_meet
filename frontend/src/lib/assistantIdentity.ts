/**
 * The Meet AI assistant's LiveKit identity (docs/AI_ASSISTANT.md).
 *
 * Kept free of imports so the recording / livestream page can use it without
 * pulling in the SSO and chat code of lib/assistant.ts.
 */
export const ASSISTANT_IDENTITY_PREFIX = "ai-assistant-";

export function isAssistantIdentity(identity: string | null | undefined): boolean {
  return !!identity && identity.startsWith(ASSISTANT_IDENTITY_PREFIX);
}

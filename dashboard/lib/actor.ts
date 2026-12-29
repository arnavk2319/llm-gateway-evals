/** Who is making this request, for the gateway's audit log. Set when the session is resolved, read when calling the gateway. */
import { AsyncLocalStorage } from "node:async_hooks";

const store = new AsyncLocalStorage<{ actor?: string }>();

/** Remember the signed-in person for the rest of this request. Isolated per request: one request never sees another's. */
export function setActor(email: string): void {
  const cur = store.getStore();
  if (cur) cur.actor = email;
  else store.enterWith({ actor: email });
}

export const getActor = (): string | undefined => store.getStore()?.actor;

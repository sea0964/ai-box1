import type { User } from "oidc-client-ts";

export const SILENT_REQUEST_TIMEOUT_SECONDS = 10;
export const RENEW_RETRY_DELAY_MS = 2_000;
export const MAX_RENEW_ATTEMPTS = 2;

export type AuthRenewalState =
  | "IDLE"
  | "VALID"
  | "RENEWING"
  | "RETRYING"
  | "REAUTH_REQUIRED"
  | "EXPIRED";

export type AuthRenewalSnapshot = {
  readonly state: AuthRenewalState;
  readonly user: User | null;
};

type TokenEventHandler = () => void | Promise<void>;

type RenewalManager = {
  readonly events: {
    addAccessTokenExpiring(handler: TokenEventHandler): () => void;
    addAccessTokenExpired(handler: TokenEventHandler): () => void;
  };
  getUser(): Promise<User | null>;
  signinSilent(options: { silentRequestTimeoutInSeconds: number }): Promise<User | null>;
  removeUser(): Promise<void>;
};

type Scheduler = {
  setTimeout(callback: () => void, delayMilliseconds: number): unknown;
  clearTimeout(handle: unknown): void;
};

type ControllerOptions = {
  readonly scheduler?: Scheduler;
};

type SnapshotListener = (snapshot: AuthRenewalSnapshot) => void;

const browserScheduler: Scheduler = {
  setTimeout: (callback, delayMilliseconds) => window.setTimeout(callback, delayMilliseconds),
  clearTimeout: (handle) => window.clearTimeout(handle as number),
};

function cycleKey(user: User): string {
  return `${String(user.profile.sub ?? "")}:${String(user.expires_at ?? "")}`;
}

export function createAuthRenewalController(
  manager: RenewalManager,
  options: ControllerOptions = {},
) {
  const scheduler = options.scheduler ?? browserScheduler;
  const listeners = new Set<SnapshotListener>();
  let snapshot: AuthRenewalSnapshot = { state: "IDLE", user: null };
  let started = false;
  let activeGeneration = 0;
  let inFlight = false;
  let retryTimer: unknown = null;
  let activeCycleKey: string | null = null;
  let terminalCycleKey: string | null = null;

  const publish = (nextSnapshot: AuthRenewalSnapshot) => {
    snapshot = nextSnapshot;
    for (const listener of listeners) listener(snapshot);
  };

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      scheduler.clearTimeout(retryTimer);
      retryTimer = null;
    }
  };

  const syncUser = (user: User | null) => {
    if (!user) {
      activeGeneration += 1;
      inFlight = false;
      activeCycleKey = null;
      terminalCycleKey = null;
      clearRetryTimer();
      publish({ state: "IDLE", user: null });
      return;
    }

    const nextCycleKey = cycleKey(user);
    const isNewCycle = nextCycleKey !== activeCycleKey;
    activeCycleKey = nextCycleKey;
    if (isNewCycle) terminalCycleKey = null;
    if (isNewCycle || snapshot.state === "IDLE") {
      publish({ state: "VALID", user });
      return;
    }
    snapshot = { ...snapshot, user };
  };

  const expire = async () => {
    activeGeneration += 1;
    inFlight = false;
    clearRetryTimer();
    snapshot = { state: "EXPIRED", user: null };
    publish(snapshot);
    await manager.removeUser();
  };

  const attemptRenewal = async (
    attemptNumber: number,
    generation: number,
    expiryCycleKey: string,
  ): Promise<void> => {
    if (generation !== activeGeneration || snapshot.state === "EXPIRED") return;
    inFlight = true;
    publish({
      state: attemptNumber === 1 ? "RENEWING" : "RETRYING",
      user: snapshot.user,
    });

    try {
      const renewedUser = await manager.signinSilent({
        silentRequestTimeoutInSeconds: SILENT_REQUEST_TIMEOUT_SECONDS,
      });
      inFlight = false;
      if (generation !== activeGeneration) {
        await manager.removeUser();
        return;
      }
      if (!renewedUser || renewedUser.expired) {
        throw new Error("OIDC renewal returned no valid user");
      }
      clearRetryTimer();
      syncUser(renewedUser);
    } catch {
      inFlight = false;
      if (generation !== activeGeneration) {
        await manager.removeUser();
        return;
      }
      if (attemptNumber < MAX_RENEW_ATTEMPTS) {
        publish({ state: "RETRYING", user: snapshot.user });
        retryTimer = scheduler.setTimeout(() => {
          retryTimer = null;
          void attemptRenewal(attemptNumber + 1, generation, expiryCycleKey);
        }, RENEW_RETRY_DELAY_MS);
        return;
      }
      terminalCycleKey = expiryCycleKey;
      publish({ state: "REAUTH_REQUIRED", user: snapshot.user });
    }
  };

  const onAccessTokenExpiring = async () => {
    if (inFlight || retryTimer !== null) return;
    const currentUser = snapshot.user ?? (await manager.getUser());
    if (!currentUser || currentUser.expired) {
      await expire();
      return;
    }
    const expiryCycleKey = cycleKey(currentUser);
    if (terminalCycleKey === expiryCycleKey) return;
    if (!currentUser.refresh_token) {
      terminalCycleKey = expiryCycleKey;
      publish({ state: "REAUTH_REQUIRED", user: currentUser });
      return;
    }
    activeCycleKey = expiryCycleKey;
    const generation = activeGeneration + 1;
    activeGeneration = generation;
    await attemptRenewal(1, generation, expiryCycleKey);
  };

  const start = () => {
    if (started) return;
    started = true;
    manager.events.addAccessTokenExpiring(onAccessTokenExpiring);
    manager.events.addAccessTokenExpired(expire);
  };

  const subscribe = (listener: SnapshotListener) => {
    listeners.add(listener);
    listener(snapshot);
    return () => listeners.delete(listener);
  };

  return {
    start,
    syncUser,
    expire,
    subscribe,
    getSnapshot: () => snapshot,
  };
}

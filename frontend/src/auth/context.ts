/**
 * The auth context itself, apart from the provider that fills it.
 *
 * Kept in its own module so a component that only *peeks* at who is signed in —
 * ErrorNotice, which renders on public pages and in tests with no provider at all —
 * does not depend on AuthProvider.tsx. Tests routinely replace that module with a mock
 * holding just the hooks they need; a peek routed through it would break every one of
 * them that happens to render an error.
 */

import { createContext, useContext } from "react";

import type { TokenPair, User } from "../api/types";

/**
 * `keepPlace` says whether sign-in should return to the page that was showing. Yes for
 * a deep link or an expired session — the same person is coming back. No after the
 * sign-out button: whoever signs in next may be someone else, and the last page was
 * the previous user's.
 */
export type AuthState =
  | { status: "loading" }
  | { status: "unavailable" } // a session to restore, but the API did not answer
  | { status: "signed-out"; keepPlace: boolean }
  | { status: "signed-in"; user: User };

export interface AuthContextValue {
  state: AuthState;
  /** From "unavailable": try restoring the session again. */
  retry: () => void;
  signIn: (email: string, password: string) => Promise<void>;
  /** Sign in with a pair some other endpoint handed out — accepting an invitation
   * answers with one, so the new recruiter does not type their password twice. */
  adoptSession: (tokens: TokenPair) => Promise<void>;
  signOut: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * The signed-in user, or null — signed out, still restoring, or rendered outside
 * <AuthProvider>. Never throws, unlike useUser: for components that show a little more
 * to some roles but work for anyone.
 */
export function useOptionalUser(): User | null {
  const context = useContext(AuthContext);
  return context?.state.status === "signed-in" ? context.state.user : null;
}

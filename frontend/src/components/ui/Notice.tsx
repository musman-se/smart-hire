import type { ReactNode } from "react";

import { ApiError } from "../../api/client";
import { useOptionalUser } from "../../auth/context";
import { isAdmin } from "../../auth/roles";
import { cx } from "../../lib/cx";
import { traceUrl } from "../../lib/opsLinks";
import { Button } from "./Button";
import { Icon, type IconName } from "./Icon";

export type NoticeTone = "info" | "success" | "warning" | "rule" | "error";

const TONE_ICON: Record<NoticeTone, IconName> = {
  info: "info",
  success: "check-circle",
  warning: "alert-triangle",
  rule: "alert-triangle",
  error: "alert-circle",
};

export interface NoticeProps {
  tone?: NoticeTone;
  title?: ReactNode;
  children?: ReactNode;
  /** Shown under the message but not announced with it: a reference to quote, a link
   * to a tool. A screen reader reaches it by reading on, instead of hearing a 32-digit
   * id read out in every alert. */
  aside?: ReactNode;
  /** Buttons under the message. */
  action?: ReactNode;
  className?: string;
}

/** An inline message block. Errors and rule violations are announced (role="alert") —
 * the title and message only; the other tones are not, so they do not interrupt. */
export function Notice({ tone = "info", title, children, aside, action, className }: NoticeProps) {
  const urgent = tone === "error" || tone === "rule";
  return (
    <div className={cx("notice", `notice-${tone}`, className)}>
      <Icon name={TONE_ICON[tone]} size={16} />
      <div className="notice-body">
        <div role={urgent ? "alert" : undefined}>
          {title && <span className="notice-title">{title}</span>}
          {children}
        </div>
        {aside && <p className="notice-aside">{aside}</p>}
        {action && <div className="notice-actions">{action}</div>}
      </div>
    </div>
  );
}

/**
 * Turns a backend error code into something a user can act on.
 *
 * The rule violations are not bugs — they are the platform working — so they read as
 * guidance (`rule: true`, amber) rather than failure (red). Unmapped codes fall back to
 * the server's own message, so a new backend error still surfaces usefully instead of
 * vanishing.
 */
export const RULE_COPY: Record<string, { title: string; rule: boolean; message?: string }> = {
  duplicate_application: { title: "Already applied", rule: true },
  not_eligible: { title: "Not eligible for this role", rule: true },
  application_limit_reached: { title: "Application limit reached", rule: true },
  job_capacity_reached: { title: "This job is full", rule: true },
  job_not_open: { title: "Job is not accepting applications", rule: true },
  invalid_stage_transition: { title: "That stage change is not allowed", rule: true },
  duplicate_email: { title: "Email already registered — sign in instead", rule: true },
  invalid_credentials: { title: "Could not sign in", rule: false },
  not_authenticated: { title: "Signed out", rule: false },
  invalid_token: { title: "Your session has ended", rule: false },
  forbidden: { title: "Not allowed for your role", rule: true },
  account_deactivated: { title: "This account has been deactivated", rule: true },
  invalid_invitation: { title: "This invitation link no longer works", rule: true },
  invitation_not_allowed: { title: "No invitation needed", rule: true },
  cannot_deactivate_self: { title: "You cannot deactivate your own account", rule: true },
  workflow_unavailable: { title: "The workflow engine is unavailable", rule: false },
  // The server's own message names the header; a person needs to know it is safe to
  // press the button again (useIdempotencyKey resends the same key).
  // The run may have started (the job stays "processing"): the advice is to look,
  // not to assume nothing happened.
  workflow_start_unknown: {
    title: "Publishing may have started",
    rule: true,
    message:
      "The workflow engine was slow to answer. Check the job in a moment — if it is still stuck, restart publishing.",
  },
  idempotency_in_progress: {
    title: "Still processing your first attempt",
    rule: true,
    message: "Your first attempt is still being saved. Try again in a moment — it will not be done twice.",
  },
  idempotency_key_reused: { title: "Request changed since the first attempt", rule: false },
  validation_error: { title: "Check the form", rule: false },
  not_found: { title: "Not found", rule: false },
  internal_error: { title: "Something went wrong", rule: false },
};

export interface DescribedError {
  title: string;
  message: string;
  /** A business rule doing its job, rather than a failure. */
  rule: boolean;
}

/** Title, message and kind for any thrown value — shared by ErrorNotice and toasts. */
export function describeError(error: unknown): DescribedError {
  if (error instanceof ApiError) {
    const copy = RULE_COPY[error.code];
    return {
      title: copy?.title ?? "Request failed",
      message: copy?.message ?? error.message,
      rule: copy?.rule ?? false,
    };
  }
  return {
    title: "Could not reach the API",
    message: error instanceof Error ? error.message : String(error),
    rule: false,
  };
}

/**
 * The reference a person can quote when reporting a failure: "code · request id · trace
 * id". The request id is cut to 8 characters, as it always has been — enough to find
 * the log lines. The trace id stays whole: it is pasted into Jaeger, which needs all 32
 * digits. Nothing for an error the API did not answer with, or one it could not trace
 * back to a request.
 */
export function errorReference(error: unknown): string | null {
  if (!(error instanceof ApiError) || (!error.requestId && !error.traceId)) return null;
  return [error.code, error.requestId?.slice(0, 8), error.traceId].filter(Boolean).join(" · ");
}

/** Renders nothing for a falsy error, so it can sit permanently under a form. With
 * `onRetry`, a failed read offers "Try again" instead of leaving the reader stuck.
 *
 * Admins also get "View trace", opening the failed request in Jaeger — when the build
 * knows where Jaeger is (VITE_JAEGER_URL). Everyone else keeps a reference to quote:
 * the tracing tools are for the people who run SmartHire. */
export function ErrorNotice({
  error,
  className,
  onRetry,
}: {
  error: unknown;
  className?: string;
  onRetry?: () => void;
}) {
  const user = useOptionalUser();
  if (!error) return null;
  const { title, message, rule } = describeError(error);
  const reference = errorReference(error);
  const trace =
    user && isAdmin(user.role) && error instanceof ApiError ? traceUrl(error.traceId) : undefined;

  return (
    <Notice
      tone={rule ? "rule" : "error"}
      title={title}
      className={className}
      // The reference sits outside the announcement: what is announced is what went
      // wrong; the ids are for quoting, and a screen reader still reaches them.
      aside={
        (reference || trace) && (
          <>
            {reference && <code className="notice-reference">({reference})</code>}
            {reference && trace && " "}
            {trace && (
              <a className="notice-link" href={trace} target="_blank" rel="noopener noreferrer">
                View trace <Icon name="external-link" size={12} />
                <span className="sr-only"> (opens in a new tab)</span>
              </a>
            )}
          </>
        )
      }
      action={
        onRetry && (
          <Button size="sm" leftIcon="refresh" onClick={onRetry}>
            Try again
          </Button>
        )
      }
    >
      {message}
    </Notice>
  );
}

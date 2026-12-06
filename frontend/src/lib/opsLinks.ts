/**
 * Links to the tools that run beside SmartHire — Grafana, Jaeger, Prometheus, Mailpit,
 * the RabbitMQ and Kafka UIs, Temporal. This is the only file that reads the
 * `VITE_*_URL` tool-link variables (see frontend/.env.example), so a renamed variable or
 * a new tool is a change in one place.
 *
 * The values are fixed when the bundle is built on the host — the web image copies a
 * host-built `dist`, so setting them on the container does nothing. An unset or blank
 * one reads as `undefined`, and whatever links to that tool is simply not shown: a dev
 * stack without Jaeger gets no dead "View trace" links. Temporal alone has a default,
 * because every SmartHire stack runs it.
 *
 * Each property is a getter that reads `import.meta.env` when asked rather than once at
 * import. Vite still inlines the values at build time; under Vitest it means
 * `vi.stubEnv` takes effect without reloading the module.
 */

const DEFAULT_TEMPORAL_UI_URL = "http://localhost:8233";

/** A trace id as OpenTelemetry writes it: 32 lower-case hex digits. Anything else is not
 * a trace Jaeger could open, so it gets no link. */
const TRACE_ID = /^[0-9a-f]{32}$/;

/** Blank → undefined; a trailing slash dropped so paths can be appended with one "/". */
function readUrl(value: string | undefined): string | undefined {
  const trimmed = value?.trim();
  if (!trimmed) return undefined;
  return trimmed.replace(/\/+$/, "");
}

export const opsLinks = {
  get grafana(): string | undefined {
    return readUrl(import.meta.env.VITE_GRAFANA_URL);
  },
  get jaeger(): string | undefined {
    return readUrl(import.meta.env.VITE_JAEGER_URL);
  },
  get prometheus(): string | undefined {
    return readUrl(import.meta.env.VITE_PROMETHEUS_URL);
  },
  get mailpit(): string | undefined {
    return readUrl(import.meta.env.VITE_MAILPIT_URL);
  },
  get rabbitmq(): string | undefined {
    return readUrl(import.meta.env.VITE_RABBITMQ_UI_URL);
  },
  get kafkaUi(): string | undefined {
    return readUrl(import.meta.env.VITE_KAFKA_UI_URL);
  },
  get temporal(): string {
    return readUrl(import.meta.env.VITE_TEMPORAL_UI_URL) ?? DEFAULT_TEMPORAL_UI_URL;
  },
};

/** Jaeger's page for one trace — only when Jaeger is configured and the id is a real
 * trace id, so the caller can render the link or not on this alone. */
export function traceUrl(traceId: string | null | undefined): string | undefined {
  const jaeger = opsLinks.jaeger;
  if (!jaeger || !traceId || !TRACE_ID.test(traceId)) return undefined;
  return `${jaeger}/trace/${traceId}`;
}

/** The Temporal UI's page for one workflow run, in the `default` namespace SmartHire
 * uses. Workflow ids carry a job id and a colon or two, hence the encoding. */
export function workflowUrl(workflowId: string): string {
  return `${opsLinks.temporal}/namespaces/default/workflows/${encodeURIComponent(workflowId)}`;
}

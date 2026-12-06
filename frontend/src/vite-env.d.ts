/// <reference types="vite/client" />

/**
 * The build-time variables the console reads. All optional: an unset tool link hides
 * whatever would point at that tool (see lib/opsLinks.ts, their only reader).
 */
interface ImportMetaEnv {
  readonly VITE_API_URL?: string;
  readonly VITE_GRAFANA_URL?: string;
  readonly VITE_JAEGER_URL?: string;
  readonly VITE_PROMETHEUS_URL?: string;
  readonly VITE_MAILPIT_URL?: string;
  readonly VITE_RABBITMQ_UI_URL?: string;
  readonly VITE_KAFKA_UI_URL?: string;
  readonly VITE_TEMPORAL_UI_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}

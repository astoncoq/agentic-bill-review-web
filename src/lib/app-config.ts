export const appConfig = {
  name: "Agentic Bill Review",
  subtitle: "Open Telco IT · Client Demo",
  phase: "Phase 0 · Web foundation",
} as const;

export function configured(value: string | undefined): boolean {
  return Boolean(value && value.trim().length > 0);
}

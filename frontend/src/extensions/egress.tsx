/**
 * What a deployment can add to the dashboard's egress badge and Egress tab.
 *
 * `@extensions/egress` resolves to `src/local/egress.tsx` when a deployment has one and to this file otherwise
 * (`paths` in tsconfig.json). This build adds nothing.
 */
export type EgressRange = "month" | "week" | "all";

export type EgressExtensionProps = {
  /** GET a gateway path as JSON, with the dashboard's client headers. */
  load: (path: string) => Promise<unknown>;
  range: EgressRange;
  /** Changes whenever the dashboard reloads its egress numbers. */
  refresh: number;
};

/** Left of the VPN status in the header badge. */
// eslint-disable-next-line @typescript-eslint/no-unused-vars
export function EgressBadge(props: EgressExtensionProps) {
  return null;
}

/** Above the VPN panel in the Egress tab. */
// eslint-disable-next-line @typescript-eslint/no-unused-vars
export function EgressPanel(props: EgressExtensionProps) {
  return null;
}

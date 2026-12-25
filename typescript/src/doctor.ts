import { ConsoleAudit, JsonlAudit, MemoryAudit } from "./audit.ts";
import type { Gateway } from "./gateway.ts";
import { Control } from "./policy.ts";
import { isWrite, RiskTier } from "./types.ts";

/**
 * What to change before production, not only for a first try. Empty means nothing was found. It
 * cannot see network limits, who your login system lets approve, or where the logs go.
 */
export function doctor(gateway: Gateway): string[] {
  const { store, audit, policy, registry } = gateway;
  const say: string[] = [];
  if ((store as { inMemory?: boolean }).inMemory) {
    say.push(
      "store: in memory, so a restart forgets approvals and finished writes; " +
        "use SqliteStore or PostgresStore",
    );
  }
  if (audit instanceof MemoryAudit) {
    say.push("audit: in memory, so a restart loses it; use JsonlAudit or your own sink");
  } else if (audit instanceof ConsoleAudit) {
    say.push("audit: only goes to stderr; use JsonlAudit or your own sink");
  } else if (audit instanceof JsonlAudit && !audit.keyed) {
    say.push("audit: has no key, so whoever can edit the file can rebuild the chain");
  }
  if (!gateway.digestKey?.length) {
    say.push("digestKey: not set, so logged keys let someone test guesses about arguments");
  }
  if (!registry.pinned) {
    say.push("pins: not set, so a changed tool is accepted; commit registry.lock() and pass it");
  }
  if ((policy.controls?.[RiskTier.IRREVERSIBLE] ?? Control.APPROVE) < Control.APPROVE) {
    say.push("policy: irreversible tools run without approval");
  }
  for (const { name, tier, settings } of registry) {
    if (tier === RiskTier.IRREVERSIBLE && !settings.approverScopes?.length) {
      say.push(`${name}: no approverScopes, so anyone in the tenant can approve it`);
    }
    if (isWrite(tier) && !settings.checkStatus) {
      say.push(`${name}: no checkStatus, so a lost reply needs a person to resolve`);
    }
  }
  return say;
}

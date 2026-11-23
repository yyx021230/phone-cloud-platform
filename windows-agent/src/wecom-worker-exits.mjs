import { cleanupRoute, createCleanupRequest, physicalHosts } from './wecom-cleanup-protocol.mjs';
import { nativeProof } from './wecom-cleanup-verify.mjs';

export function createWecomExitReconciler({ config, agentDir, api, now = Date.now, probe = nativeProof }) {
  let nextAt = 0;
  let running = false;
  return async function reconcile() {
    if (running || now() < nextAt) return;
    running = true;
    nextAt = now() + 30_000;
    try {
      const { candidates } = await api(`/api/v1/windows-agents/${encodeURIComponent(config.agentId)}/wecom-worker-exits`);
      if (!Array.isArray(candidates) || !candidates.length || candidates.length > 2) return;
      const owned = candidates.filter(c => c?.binding?.agentId === config.agentId);
      const hosts = owned.map(c => physicalHosts(c.hosts));
      if (!hosts.length) return;
      const results = await probe(hosts, { config, agentDir, script: 'wecom_worker_exits.py',
        validate(proof) {
          if (!Array.isArray(proof) || proof.length !== hosts.length || proof.some(x => typeof x !== 'boolean')) {
            throw new Error('wecom_cleanup_worker_output_invalid');
          }
          return proof;
        } });
      const send = createCleanupRequest(config);
      await Promise.allSettled(owned.map(({ binding, bootstrap }, i) => results[i] && send(
        cleanupRoute(binding, 'recover-exit'), { body: { binding, bootstrap, hosts: hosts[i],
          observedAt: new Date(now()).toISOString(), exited: true, observerMachineId: hosts[i][0].machineId } })));
    } finally { running = false; }
  };
}

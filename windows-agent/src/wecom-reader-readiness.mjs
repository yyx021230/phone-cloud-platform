import { nativeProof } from "./wecom-cleanup-verify.mjs";

export async function observeWecomReader({ config, agentDir, api, canObserve, probe = nativeProof }) {
  const route = `/api/v1/windows-agents/${encodeURIComponent(config.agentId)}/wecom-reader-readiness`;
  const { probe: candidate } = await api(route);
  if (!candidate || !/^[A-Za-z0-9-]{1,64}$/.test(candidate.probeId || "")
    || !/^[A-Za-z0-9_.:-]{1,128}$/.test(candidate.serial || "") || !canObserve(candidate.serial)) return;
  const readersAbsent = await probe({ serial: candidate.serial }, {
    config, agentDir, script: "wecom_reader_readiness.py",
    validate(value) {
      if (typeof value !== "boolean") throw new Error("wecom_reader_observation_invalid");
      return value;
    }
  });
  if (canObserve(candidate.serial)) {
    await api(route, { method: "POST", body: { probeId: candidate.probeId, readersAbsent } });
  }
}

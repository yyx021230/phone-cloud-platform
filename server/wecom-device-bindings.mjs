import fs from "node:fs/promises";
import path from "node:path";
import { randomUUID } from "node:crypto";

const numeric = /^[1-9]\d{0,2}$/;
const adbSerial = /^[A-Za-z0-9_.:-]{1,128}$/;
const phone = /^1[3-9]\d{9}$/;
const revisionId = /^(?:initial|[a-f0-9-]{36})$/;
const maxBytes = 256_000;
const maxBindings = 500;

const reject = (message, statusCode = 400) => Object.assign(new Error(message), { statusCode });
const isObject = value => value !== null && typeof value === "object" && !Array.isArray(value);

function normalize(number, input) {
  if (typeof number !== "string" || !numeric.test(number) || !isObject(input) || !adbSerial.test(input.serial || "") ||
      typeof input.serial !== "string" || typeof input.enabled !== "boolean" ||
      typeof input.wecomPhone !== "string" || !phone.test(input.wecomPhone) ||
      typeof input.wecomName !== "string" || !input.wecomName || input.wecomName !== input.wecomName.trim() ||
      [...input.wecomName].length > 80 || /[\u0000-\u001f\u007f-\u009f\uD800-\uDFFF]/u.test(input.wecomName)) {
    throw reject("invalid_wecom_device_binding");
  }
  return Object.freeze({ deviceNumber: number, serial: input.serial, enabled: input.enabled,
    wecomPhone: input.wecomPhone, wecomName: input.wecomName });
}

export async function openWecomDeviceBindings({ file, legacy, devices, bindingBusy }) {
  let state = { revision: "initial", bindings: [] };
  try {
    const fileHandle = await fs.open(file, "r");
    try {
      if ((await fileHandle.stat()).size > maxBytes) throw reject("wecom_device_bindings_too_large");
      state = JSON.parse(await fileHandle.readFile("utf8"));
    } finally { await fileHandle.close(); }
  } catch (error) {
    if (error.code !== "ENOENT") throw new Error("wecom_device_bindings_unreadable", { cause: error });
  }
  function snapshot(revision, rows, disabledLegacy = []) {
    if (typeof revision !== "string" || !revisionId.test(revision) ||
        !Array.isArray(rows) || rows.length > maxBindings ||
        !Array.isArray(disabledLegacy) || disabledLegacy.length > maxBindings ||
        disabledLegacy.some(number => typeof number !== "string" || !numeric.test(number)) ||
        new Set(disabledLegacy).size !== disabledLegacy.length) throw reject("invalid_wecom_device_bindings");
    const bindings = rows.map(row => normalize(row?.deviceNumber, row));
    for (const key of ["deviceNumber", "serial", "wecomPhone"]) {
      if (new Set(bindings.map(row => row[key])).size !== bindings.length) throw reject("wecom_device_binding_conflict", 409);
    }
    const registry = { ...legacy };
    for (const number of disabledLegacy) delete registry[number];
    for (const row of bindings) {
      if (disabledLegacy.includes(row.deviceNumber)) throw reject("wecom_device_binding_conflict", 409);
      if (legacy[row.deviceNumber] && Object.keys(legacy[row.deviceNumber].appSlots).join(",") !== "main") {
        throw reject("wecom_legacy_binding_conflict", 409);
      }
      if (Object.entries(legacy).some(([number, entry]) => number !== row.deviceNumber && entry.serial === row.serial)) {
        throw reject("wecom_device_binding_conflict", 409);
      }
      if (row.enabled) registry[row.deviceNumber] = Object.freeze({ serial: row.serial, defaultAppSlot: "main",
        appSlots: Object.freeze({ main: 0 }), runtimeMain: true });
      else delete registry[row.deviceNumber];
    }
    return Object.freeze({ revision, bindings: Object.freeze(bindings),
      disabledLegacy: Object.freeze([...disabledLegacy]), registry: Object.freeze(registry) });
  }
  let current = snapshot(state.revision, state.bindings, state.disabledLegacy);
  let pending = Promise.resolve();
  let writing = "";
  async function persist(next) {
    const data = JSON.stringify({ revision: next.revision, bindings: next.bindings, disabledLegacy: next.disabledLegacy }) + "\n";
    if (Buffer.byteLength(data) > maxBytes) throw reject("wecom_device_bindings_too_large");
    await fs.mkdir(path.dirname(file), { recursive: true });
    const tmp = file + "." + next.revision + ".tmp";
    try {
      const fd = await fs.open(tmp, "wx", 0o600);
      try {
        await fd.writeFile(data);
        await fd.sync();
      } finally { await fd.close(); }
      await fs.rename(tmp, file);
    } catch (error) {
      await fs.unlink(tmp).catch(() => {});
      throw error;
    }
  }
  return {
    snapshot: () => current,
    isWriting: number => writing === number,
    update(number, input) {
      const write = pending.then(async () => {
        if (typeof number !== "string" || !numeric.test(number) || !isObject(input) ||
            typeof input.enabled !== "boolean" ||
            Object.keys(input).some(key => !["revision", "enabled", "wecomPhone", "wecomName"].includes(key))) {
          throw reject("invalid_wecom_device_binding");
        }
        if (input.revision !== current.revision) throw reject("wecom_configuration_changed", 409);
        const before = current.bindings.find(row => row.deviceNumber === number);
        const hasAccount = input.wecomPhone !== undefined || input.wecomName !== undefined;
        if (!input.enabled && hasAccount) throw reject("invalid_wecom_device_binding");
        const legacyEntry = legacy[number];
        const legacyToggle = !before && legacyEntry && !hasAccount;
        let serial;
        if (input.enabled) {
          const rows = devices().filter(device => device.deviceName === number);
          serial = rows.length === 1 ? rows[0].adb?.serial : undefined;
          if (!serial || rows[0].deviceId !== "adb:" + serial || (legacyToggle && legacyEntry.serial !== serial)) {
            throw reject("wecom_device_mapping_unconfirmed", 409);
          }
        }
        const disabledLegacy = current.disabledLegacy.filter(value => value !== number);
        let bindings = current.bindings;
        if (legacyToggle) {
          if (!input.enabled) disabledLegacy.push(number);
        } else {
          const row = normalize(number, !input.enabled && before ? { ...before, enabled: false } : { ...input, serial });
          if (row.enabled && (!before || row.serial !== before.serial || row.wecomPhone !== before.wecomPhone) &&
              bindingBusy(number, row.serial, before?.serial)) throw reject("wecom_device_busy", 409);
          bindings = [...bindings.filter(b => b.deviceNumber !== number), row];
        }
        const next = snapshot(randomUUID(), bindings, disabledLegacy);
        writing = number;
        try {
          await persist(next);
          current = next;
        } finally { writing = ""; }
        return next;
      });
      pending = write.catch(() => {});
      return write;
    },
  };
}

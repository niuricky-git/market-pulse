#!/usr/bin/env node
/**
 * Client-compatible AES-256-GCM + PBKDF2-SHA256 vault encryptor & verifier.
 * Uses WebCrypto (globalThis.crypto.subtle) so ciphertext decrypts identically
 * in Safari, Chrome, Edge, and Firefox without external libraries.
 *
 * Usage:
 *   node scripts/encrypt_vault.mjs encrypt <plain.json> <out.enc.json> <pin>
 *   node scripts/encrypt_vault.mjs verify  <in.enc.json> <pin>
 */

import fs from 'node:fs';
import { webcrypto } from 'node:crypto';

const subtle = webcrypto.subtle;
const ITERATIONS = 200000;

function toBase64(uint8) {
  return Buffer.from(uint8).toString('base64');
}

function fromBase64(b64) {
  return new Uint8Array(Buffer.from(b64, 'base64'));
}

async function deriveKey(pin, saltBytes, iterations = ITERATIONS) {
  const enc = new TextEncoder();
  const baseKey = await subtle.importKey(
    'raw',
    enc.encode(pin),
    'PBKDF2',
    false,
    ['deriveKey']
  );
  return subtle.deriveKey(
    {
      name: 'PBKDF2',
      salt: saltBytes,
      iterations,
      hash: 'SHA-256',
    },
    baseKey,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt', 'decrypt']
  );
}

async function encryptVault(plainText, pin) {
  const salt = webcrypto.getRandomValues(new Uint8Array(16));
  const iv = webcrypto.getRandomValues(new Uint8Array(12));
  const key = await deriveKey(pin, salt, ITERATIONS);
  const encoded = new TextEncoder().encode(plainText);
  const cipherBuf = await subtle.encrypt({ name: 'AES-GCM', iv }, key, encoded);

  return {
    v: 1,
    kdf: 'PBKDF2-SHA256',
    iterations: ITERATIONS,
    cipher: 'AES-256-GCM',
    salt: toBase64(salt),
    iv: toBase64(iv),
    ct: toBase64(new Uint8Array(cipherBuf)),
  };
}

async function decryptVault(vaultObj, pin) {
  const salt = fromBase64(vaultObj.salt);
  const iv = fromBase64(vaultObj.iv);
  const ct = fromBase64(vaultObj.ct);
  const key = await deriveKey(pin, salt, vaultObj.iterations || ITERATIONS);
  const plainBuf = await subtle.decrypt({ name: 'AES-GCM', iv }, key, ct);
  return new TextDecoder().decode(plainBuf);
}

async function main() {
  const [cmd, arg1, arg2, arg3] = process.argv.slice(2);
  const envPass = process.env.VAULT_PASSPHRASE || process.env.VAULT_PIN || '';
  if (cmd === 'encrypt') {
    const pin = arg3 || envPass;
    if (!arg1 || !arg2 || !pin) {
      console.error('Usage: VAULT_PASSPHRASE=... node scripts/encrypt_vault.mjs encrypt <plain.json> <out.enc.json>');
      process.exit(1);
    }
    if (arg3) {
      console.warn('WARN: Passing passphrase via CLI argument exposes it to ps/shell history; prefer VAULT_PASSPHRASE env var.');
    }
    const raw = fs.readFileSync(arg1, 'utf8');
    // Validate JSON before encrypting
    const parsed = JSON.parse(raw);
    const encObj = await encryptVault(JSON.stringify(parsed), pin);
    fs.writeFileSync(arg2, JSON.stringify(encObj, null, 2) + '\n', 'utf8');

    // Immediate round-trip decryption verification
    const checkStr = await decryptVault(encObj, pin);
    const checkObj = JSON.parse(checkStr);
    if (!checkObj || !Array.isArray(checkObj.holdings)) {
      throw new Error('Round-trip verification failed: holdings array missing');
    }
    console.log(`OK: Encrypted ${checkObj.holdings.length} holdings -> ${arg2} (verified round-trip AES-256-GCM).`);
  } else if (cmd === 'verify') {
    const pin = arg2 || envPass;
    if (!arg1 || !pin) {
      console.error('Usage: VAULT_PASSPHRASE=... node scripts/encrypt_vault.mjs verify <in.enc.json>');
      process.exit(1);
    }
    if (arg2) {
      console.warn('WARN: Passing passphrase via CLI argument exposes it to ps/shell history; prefer VAULT_PASSPHRASE env var.');
    }
    const encObj = JSON.parse(fs.readFileSync(arg1, 'utf8'));
    const plain = await decryptVault(encObj, pin);
    const parsed = JSON.parse(plain);
    console.log(`OK: Verified ${arg1} -> schema v${parsed.schemaVersion}, ${parsed.holdings?.length ?? 0} holdings, ${parsed.bonds?.length ?? 0} bonds.`);
  } else {
    console.error('Unknown command. Use "encrypt" or "verify".');
    process.exit(1);
  }
}

main().catch((err) => {
  console.error('ERROR:', err.message);
  process.exit(1);
});

/**
 * wa_client.js - shared WhatsApp Web client bootstrap for wa_sync.js and wa_bridge.js.
 *
 * Both scripts reuse the same linked session (saved under .wwebjs_auth/), so linking happens
 * at most once: whichever script you run first shows the QR code, and the other then connects
 * straight away. This is the one authorization step WhatsApp requires and there is no flag or
 * setting here that skips it - see the comment at the top of wa_sync.js for why.
 */
'use strict';

const path = require('path');
const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');

function createClient() {
  return new Client({ authStrategy: new LocalAuth({ dataPath: path.join(__dirname, '.wwebjs_auth') }) });
}

/** Resolves once the client is ready to use; rejects on auth failure. Caller still owns
 *  'message' / 'disconnected' handling for anything after that. */
function connect(client) {
  return new Promise((resolve, reject) => {
    client.on('qr', (qr) => {
      console.log('\nScan this QR code in WhatsApp > Settings > Linked devices > Link a device:\n');
      qrcode.generate(qr, { small: true });
    });
    client.on('authenticated', () => console.log('Authenticated.'));
    client.on('auth_failure', (m) => reject(new Error('Authentication failed: ' + m)));
    client.on('ready', () => resolve());
    client.initialize().catch(reject);
  });
}

module.exports = { createClient, connect };

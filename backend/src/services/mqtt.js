const mqtt = require("mqtt");
const fs = require("fs");
const crypto = require("crypto");
const { broadcast } = require("./sse");

let client;


const SETTINGS_RESULT_TOPIC = "beggy/pi/settings_result";
const pendingSettings = new Map();
const SETTINGS_REPLY_TIMEOUT_MS = 60000;

function normalizePem(raw, name) {
  const s = raw
    .trim()
    .replace(/^["']|["']$/g, "")
    .replace(/\\r/g, "")
    .replace(/\\n/g, "\n")
    .replace(/\r/g, "");

  const blocks = [...s.matchAll(/-----BEGIN ([A-Z0-9 ]+)-----([\s\S]*?)-----END \1-----/g)];
  if (blocks.length === 0) {
    // safe to log: only the first characters, which should be the BEGIN header
    throw new Error(`${name} contains no PEM block (length=${s.length}, starts with: ${JSON.stringify(s.slice(0, 30))})`);
  }

  return blocks
    .map(([, label, body]) => {
      const b64 = body.replace(/\s+/g, "");
      return `-----BEGIN ${label}-----\n${b64.match(/.{1,64}/g).join("\n")}\n-----END ${label}-----\n`;
    })
    .join("");
}

function loadCredential(pemEnv, pathEnv) {
  if (process.env[pemEnv]) {
    return Buffer.from(normalizePem(process.env[pemEnv], pemEnv));
  }
  if (process.env[pathEnv]) {
    return fs.readFileSync(process.env[pathEnv]);
  }
  throw new Error(`Set either ${pemEnv} or ${pathEnv}`);
}

// AWS IoT disconnects an existing connection when another client connects
// with the same client ID. During an ECS rolling deploy the old and new tasks
// run side by side, so each process gets its own suffix. The suffix is fixed
// for the life of the process, so reconnects reuse the same ID.
function buildClientId() {
  const base = process.env.IOT_CLIENT_ID || "beggy-backend";
  return `${base}-${crypto.randomBytes(4).toString("hex")}`;
}

function connectMQTT() {
  const options = {
    clientId: buildClientId(),
    ca: loadCredential("IOT_CA_PEM", "IOT_CA_PATH"),
    cert: loadCredential("IOT_CERT_PEM", "IOT_CERT_PATH"),
    key: loadCredential("IOT_KEY_PEM", "IOT_KEY_PATH"),
    clean: true,
    reconnectPeriod: 5000,
    connectTimeout: 30000
  };

  client = mqtt.connect(`mqtts://${process.env.IOT_ENDPOINT}:8883`, options);

  client.on("connect", (connack) => {
    console.log(
      "Connected to AWS IoT Core as",
      options.clientId,
      "sessionPresent:",
      Boolean(connack && connack.sessionPresent)
    );
    client.subscribe("beggy/#", { qos: 1 }, (error, granted) => {
      if (error) return console.error("MQTT subscribe error:", error);

      // AWS IoT does not return an error when the policy denies a subscribe;
      // it sets qos 128 in the SUBACK instead.
      console.log("Subscribe granted:", JSON.stringify(granted));
      const rejected = (granted || []).filter((g) => g.qos === 128);
      if (rejected.length > 0) {
        console.error(
          "MQTT subscribe REJECTED by AWS IoT policy (check iot:Subscribe / iot:Receive):",
          rejected.map((g) => g.topic).join(", ")
        );
      } else {
        console.log("Subscribed to beggy/#");
      }
    });
  });

  let messageCount = 0;

  client.on("message", (topic, message) => {
  messageCount += 1;
  if (process.env.MQTT_DEBUG === "1" || messageCount <= 5) {
    console.log("MQTT in:", topic);
  }

  let payload;

  try {
    payload = JSON.parse(message.toString());
  } catch (error) {
    console.error("Invalid MQTT JSON on", topic, ":", error.message);
    return;
  }

  try {
    const messageData = {
      topic,
      payload,
      received_at: new Date().toISOString()
    };

    broadcast("mqtt", messageData);

    if (topic === SETTINGS_RESULT_TOPIC) {
      const rawRequestId = payload.request_unix_ms;

      const requestUnixMs =
        rawRequestId === undefined || rawRequestId === null
          ? NaN
          : Number(rawRequestId);

      const validRequestId = Number.isSafeInteger(requestUnixMs);
      const requestKey = validRequestId
        ? String(requestUnixMs)
        : null;

      const pending = requestKey
        ? pendingSettings.get(requestKey)
        : null;

      if (pending) {
        clearTimeout(pending.timer);
        pendingSettings.delete(requestKey);
      }

      broadcast("settings_result", {
        ...payload,
        correlation_matched: Boolean(pending)
      });

      if (!pending) {
        console.warn(
          "Unmatched settings result:",
          payload.request_unix_ms
        );
      } else {
        console.log(
          "Matched settings response:",
          requestUnixMs
        );
      }
    }

    // processNotification(topic, payload);

  } catch (error) {
    console.error("Error handling MQTT message:", error);
  }
});
  client.on("reconnect", () => console.log("Reconnecting to AWS IoT Core"));
  client.on("error", (error) => console.error("MQTT error:", error.message));
  client.on("close", () => console.log("MQTT connection closed"));
  client.on("offline", () => console.log("MQTT client offline"));
  client.on("disconnect", (packet) =>
    console.log("MQTT disconnect from broker:", packet && packet.reasonCode)
  );

  return client;
}

const SETTINGS_TOPIC = "beggy/pi/settings";

function publishSettings(patch) {
  return new Promise((resolve, reject) => {
    if (!client || !client.connected) {
      return reject(new Error("MQTT client is not connected"));
    }

    const unixMs = Date.now();
    const requestKey = String(unixMs);

    const payload = {
      type: "settings_update",
      unix_ms: unixMs,
      device: "beggy-pi",
      settings: patch
    };

    const timer = setTimeout(() => {
      pendingSettings.delete(requestKey);

      console.warn(
        "Settings reply timeout:",
        unixMs
      );
    }, SETTINGS_REPLY_TIMEOUT_MS);

    timer.unref?.();

    pendingSettings.set(requestKey, {
      timer,
      payload
    });

    client.publish(
      SETTINGS_TOPIC,
      JSON.stringify(payload),
      { qos: 1, retain: false },
      (error) => {
        if (error) {
          clearTimeout(timer);
          pendingSettings.delete(requestKey);
          return reject(error);
        }

        console.log("Published settings update:", payload);
        resolve(payload);
      }
    );
  });
}

module.exports = {
  connectMQTT,
  publishSettings
};
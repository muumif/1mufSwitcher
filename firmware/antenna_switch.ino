// Remote Antenna Switch Controller firmware
//
// Raspberry Pi Pico (RP2040, Arduino framework) + W5500 Ethernet module (SPI0)
// driving a 6-channel opto-isolated relay board that switches +12V control
// lines into an AT-16-2 6-way coax antenna switch.
//
// Requires:
//   - Board package: "Raspberry Pi Pico/RP2040" by Earle Philhower
//   - Library: Arduino "Ethernet" library, version >= 2.0.0
//     (older bundled versions do not have EthernetServer::accept(), which
//     this firmware requires for multi-client support)
//
// See README.md for wiring, flashing, and protocol details.

#include <SPI.h>
#include <Ethernet.h>
#include <EthernetUdp.h>
#include <EEPROM.h>

// ============================================================================
// Configuration
// ============================================================================

// Set to 0 to compile out all Serial debug output.
#define DEBUG_SERIAL 1

// --- Network ---
static const uint8_t MAC_ADDR[6]   = {0xDE, 0xAD, 0xBE, 0xEF, 0x10, 0x32};
static const IPAddress LOCAL_IP   (10, 0, 10, 32);
static const IPAddress GATEWAY_IP (10, 0, 10, 1);
static const IPAddress SUBNET_MASK(255, 255, 255, 0);
#define TCP_PORT 5000

// --- W5500 SPI / control pins ---
#define W5500_CS_PIN   17
#define W5500_RST_PIN  21
#define SPI_SCLK_PIN   18
#define SPI_MISO_PIN   16
#define SPI_MOSI_PIN   19
// GP20 (the W5500's INT pin, previously used for RST) is intentionally
// unused by this firmware; may be left unconnected.

// --- Relays ---
// IN1..IN6 on the relay board, active-LOW (LOW = relay energized/ON).
// RELAY_PINS[n-1] is the GPIO energized for antenna n. Reversed from the
// GP2..GP7 physical order (rather than {2,3,4,5,6,7}) because the relay
// board <-> AT-16-2 harness is connected flipped end-to-end on this unit:
// antenna 1 is wired to the AT-16 port that channel 6's relay actually
// drives, and vice versa (2<->5, 3<->4 likewise). This corrects for that
// in software instead of re-wiring the harness -- if the harness is ever
// corrected physically, revert this back to {2, 3, 4, 5, 6, 7}.
static const uint8_t RELAY_PINS[6] = {7, 6, 5, 4, 3, 2};
#define BREAK_BEFORE_MAKE_MS 50

// Antenna selected automatically on every boot/reset. There is no "all off"
// state in this protocol: exactly one antenna is always selected.
#define DEFAULT_BOOT_ANTENNA 1

// --- TCP server ---
// The W5500 has 8 hardware sockets total: one reserved for the listening
// EthernetServer, one reserved for the UDP discovery responder (see below),
// leaving 6 sockets available for connected TCP clients.
#define MAX_CLIENTS 6
#define CMD_BUF_LEN 48
#define CMD_QUEUE_LEN 9   // >= MAX_CLIENTS + 1 (TCP clients + the Serial
                          // pseudo-client) so one full read-pass can't
                          // overflow it

// Sentinel "reply to" identity for the USB serial connection, which isn't
// one of the MAX_CLIENTS TCP slots (there's no EthernetClient for it) but
// still needs a clientIdx that sendTo()/isAuthed() can route on.
#define SERIAL_CLIENT_IDX -1

// --- Device identity & UDP discovery ---
// Lets a client on the same subnet find this device's IP without the user
// typing it in: the client broadcasts DISCOVERY_MAGIC on DISCOVERY_PORT, and
// every switch that hears it replies (unicast) with its name/serial/
// firmware/TCP port. This is connectionless and unauthenticated by design
// (the reply carries nothing sensitive) -- devices behind a routed VLAN or a
// VPN like Tailscale won't be found this way, since broadcast doesn't cross
// those boundaries; add them to the client's device list manually by IP
// instead (see README).
// Bump this with any change to protocol-visible behavior (a new command, a
// changed reply format, a changed validation rule, etc.) -- it's the only
// way a client (or a person on the AT-16) can tell which firmware is
// actually running on a given device, since it's reported over both the
// TCP protocol (VERSION) and UDP discovery. Not tied to EEPROM_MAGIC_BYTE,
// which is a separate, narrower concern (only the on-flash config layout).
// See CLAUDE.md for the versioning policy.
#define FIRMWARE_VERSION "1.2.0"
#define MAX_DEVICE_NAME_LEN 24
#define DEVICE_NAME_BUF_LEN (MAX_DEVICE_NAME_LEN + 1)
#define DEFAULT_DEVICE_NAME "Antenna Switch"
#define DISCOVERY_PORT 5001
#define DISCOVERY_MAGIC "ANTSWITCH_DISCOVER"

// --- Antenna labels, active flags, and admin password ---
// This device config (labels, which antennas are active, and the admin
// password gating changes to either) lives on the device itself, in
// flash-backed EEPROM emulation, not in any client's local config, so a
// client that has never connected before still sees the real names and
// which ports are safe to select as soon as it connects.
#define MAX_LABEL_LEN 24
#define LABEL_BUF_LEN (MAX_LABEL_LEN + 1)
#define MAX_PASSWORD_LEN 32
#define PASSWORD_BUF_LEN (MAX_PASSWORD_LEN + 1)
// Also large enough to hold label text; used as the generic "free text"
// argument buffer for AUTH / SETLABEL / SETPASSWORD.
#define TEXT_ARG_LEN PASSWORD_BUF_LEN
// Ship-default admin password; change it immediately via SETPASSWORD (see
// README) once the device is on the network.
#define DEFAULT_ADMIN_PASSWORD "admin"
// Bumped whenever the EEPROM record's layout changes, so a device upgraded
// from older firmware reinitializes to defaults rather than misreading old
// bytes as fields that didn't exist yet.
#define EEPROM_MAGIC_BYTE 0xA7
#define EEPROM_SIZE (1 + 6 * LABEL_BUF_LEN + 6 + PASSWORD_BUF_LEN + DEVICE_NAME_BUF_LEN)

// --- Link supervision ---
#define LINK_CHECK_INTERVAL_MS 2000
#define W5500_RESET_LOW_MS 2
#define W5500_RESET_SETTLE_MS 100
// If nonzero, unconditionally reinitialize Ethernet every N ms regardless of
// linkStatus(). Leave at 0 unless bench testing shows linkStatus() is not
// reliable for this library/chip combination (see README).
#define FORCE_PERIODIC_REINIT_MS 0

// ============================================================================
// Debug logging macro
// ============================================================================

#if DEBUG_SERIAL
// Serial now also carries the command protocol (see serviceSerial()), so
// every debug line is prefixed "# " -- never plain text -- so a client
// reading Serial can always tell debug output from a protocol reply/
// broadcast, no matter which is enabled. Tracked with a "start of line"
// flag rather than prefixing every DBG() call, so a multi-part sequence
// like DBG("a"); DBG("b"); DBGLN("c"); still emits exactly one "# " at the
// front of the assembled line instead of one per call.
//
// Plain macros rather than a template helper function: the Arduino
// build's automatic prototype generation (ctags-based) doesn't handle
// function templates in a .ino file correctly and produces a broken
// forward declaration ("'T' does not name a type"), so this avoids
// introducing any new function for it to (mis)detect.
static bool debugAtLineStart = true;
#define DBG(x) do { \
    if (debugAtLineStart) { Serial.print("# "); debugAtLineStart = false; } \
    Serial.print(x); \
  } while (0)
#define DBGLN(x) do { \
    if (debugAtLineStart) { Serial.print("# "); debugAtLineStart = false; } \
    Serial.println(x); \
    debugAtLineStart = true; \
  } while (0)
#else
  #define DBG(x)
  #define DBGLN(x)
#endif

// ============================================================================
// Data structures
// ============================================================================

enum CmdType : uint8_t {
  CMD_SET, CMD_GET, CMD_PING, CMD_ERR,
  CMD_SETLABEL, CMD_GETLABELS,
  CMD_AUTH, CMD_SETACTIVE, CMD_SETPASSWORD,
  CMD_GETNAME, CMD_SETNAME, CMD_GETSERIAL, CMD_GETVERSION
};

struct QueuedCommand {
  int8_t clientIdx;
  CmdType type;
  int8_t arg;         // antenna number (SET/SETLABEL/SETACTIVE)
  int8_t arg2;         // active flag (0/1), SETACTIVE only
  char errMsg[24];
  char textArg[TEXT_ARG_LEN];  // label text (SETLABEL) or password (AUTH/SETPASSWORD)
};

struct ClientBuffer {
  char data[CMD_BUF_LEN];
  uint8_t len;
  bool overflowed;
};

EthernetServer server(TCP_PORT);
EthernetClient clients[MAX_CLIENTS];
bool slotUsed[MAX_CLIENTS];
ClientBuffer clientBufs[MAX_CLIENTS];
EthernetUDP discoveryUdp;

QueuedCommand cmdQueue[CMD_QUEUE_LEN];
uint8_t qHead = 0, qTail = 0, qCount = 0;

// 0 is a boot-only sentinel meaning "no relay energized yet"; it is never a
// valid SET argument and is never reported to clients once setup() finishes.
int8_t currentState = 0;

char antennaLabels[6][LABEL_BUF_LEN];
bool antennaActive[6];
char adminPassword[PASSWORD_BUF_LEN];
char deviceName[DEVICE_NAME_BUF_LEN];
// Derived from MAC_ADDR at boot (not persisted -- it's not user data, and
// recomputing it is free), formatted like "EF-10-32".
char deviceSerial[9];
// Authentication is per-connection, not persisted: a client must send AUTH
// again after every (re)connect before SETLABEL/SETACTIVE/SETPASSWORD will
// be accepted from it. This applies identically to the USB serial
// pseudo-client (serialAuthed) -- it does not share auth state with, or
// affect, any TCP client's clientAuthed[] entry.
bool clientAuthed[MAX_CLIENTS];

// USB serial pseudo-client: mirrors one TCP slot's worth of state, but
// isn't part of clients[]/clientBufs[]/clientAuthed[] since there's no
// EthernetClient for it -- see SERIAL_CLIENT_IDX and serviceSerial().
ClientBuffer serialBuf;
bool serialAuthed = false;
bool serialConnected = false;  // tracks Serial's DTR-based connect/disconnect edge

unsigned long lastLinkCheck = 0;
unsigned long lastForceReinit = 0;

// ============================================================================
// Forward declarations
// ============================================================================

void safeAllRelaysOff();
void initEthernet();
int findFreeSlot();
void freeSlot(int i);
void handleAccept();
void serviceClients();
void serviceSerial();
void handleIncomingByte(ClientBuffer &buf, int8_t clientIdx, char c);
void parseAndEnqueue(int clientIdx, char *line);
bool enqueue(const QueuedCommand &cmd);
QueuedCommand dequeue();
bool isAuthed(int8_t idx);
void executeCommand(const QueuedCommand &cmd);
void doSwitch(int8_t n);
void sendTo(int i, const char *msg);
void sendStateTo(int i);
void broadcastState();
void checkLinkAndReinitIfNeeded();
void loadDeviceConfig();
void saveDeviceConfig();
void setLabel(int8_t n, const char *text);
void setActive(int8_t n, bool active);
void setAdminPassword(const char *newPassword);
void setDeviceName(const char *text);
void buildLabelsMessage(char *out, size_t outLen);
void sendLabelsTo(int i);
void broadcastLabels();
void buildActiveMessage(char *out, size_t outLen);
void sendActiveTo(int i);
void broadcastActive();
void sendNameTo(int i);
void broadcastName();
void sendSerialTo(int i);
void sendVersionTo(int i);
void serviceDiscovery();

// ============================================================================
// setup()
// ============================================================================

void setup() {
  // Safe boot: relays must be driven off before anything else runs, so the
  // AT-16 never sees a floating/undefined control line as "selected".
  safeAllRelaysOff();

  // Device config (labels, active flags, admin password, device name) is
  // the device's own persistent state, independent of relay wiring, so it
  // can be loaded before anything network-related.
  loadDeviceConfig();
  snprintf(deviceSerial, sizeof(deviceSerial), "%02X-%02X-%02X",
           MAC_ADDR[3], MAC_ADDR[4], MAC_ADDR[5]);

  // Serial is always the USB command channel now (see serviceSerial()),
  // independent of DEBUG_SERIAL, so it must be initialized unconditionally.
  Serial.begin(115200);
  unsigned long serialWaitStart = millis();
  while (!Serial && millis() - serialWaitStart < 2000) {
    // brief, bounded wait for USB CDC enumeration; never blocks forever
  }
  DBGLN("Antenna Switch Controller booting...");

  // Select the default antenna before the network comes up, so no client can
  // ever observe the boot-only currentState==0 sentinel. currentState is
  // still 0 here, so doSwitch() energizes the chosen antenna directly with
  // no de-energize step (nothing else is active yet).
  //
  // If DEFAULT_BOOT_ANTENNA has been marked inactive (no antenna physically
  // connected), boot onto the first active antenna instead, so the device
  // never automatically energizes a port an admin has flagged as unsafe. If
  // every antenna is inactive there is nothing safe to fall back to, so it
  // boots onto DEFAULT_BOOT_ANTENNA anyway -- this protocol has no "all off"
  // state, and the hardware always energizes exactly one relay.
  int8_t bootAntenna = DEFAULT_BOOT_ANTENNA;
  if (!antennaActive[bootAntenna - 1]) {
    int8_t firstActive = 0;
    for (int8_t i = 1; i <= 6; i++) {
      if (antennaActive[i - 1]) { firstActive = i; break; }
    }
    if (firstActive != 0) {
      DBGLN("Default boot antenna is inactive; selecting first active antenna instead");
      bootAntenna = firstActive;
    } else {
      DBGLN("All antennas marked inactive; booting onto configured default anyway");
    }
  }
  doSwitch(bootAntenna);

  initEthernet();

  for (int i = 0; i < MAX_CLIENTS; i++) {
    slotUsed[i] = false;
    clientBufs[i].len = 0;
    clientBufs[i].overflowed = false;
    clientAuthed[i] = false;
  }
  serialBuf.len = 0;
  serialBuf.overflowed = false;
  serialAuthed = false;
  serialConnected = false;

  DBG("Ready. Listening on ");
  DBG(LOCAL_IP);
  DBG(":");
  DBGLN(TCP_PORT);

  lastLinkCheck = millis();
  lastForceReinit = millis();
}

void safeAllRelaysOff() {
  for (int i = 0; i < 6; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    digitalWrite(RELAY_PINS[i], HIGH);   // active-LOW board: HIGH = off
  }
}

void initEthernet() {
  // Hardware reset pulse for the W5500.
  pinMode(W5500_RST_PIN, OUTPUT);
  digitalWrite(W5500_RST_PIN, LOW);
  delay(W5500_RESET_LOW_MS);
  digitalWrite(W5500_RST_PIN, HIGH);
  delay(W5500_RESET_SETTLE_MS);

  SPI.setRX(SPI_MISO_PIN);
  SPI.setTX(SPI_MOSI_PIN);
  SPI.setSCK(SPI_SCLK_PIN);
  SPI.begin();

  Ethernet.init(W5500_CS_PIN);
  // Static-IP overload: avoids the multi-second blocking DHCP timeout.
  Ethernet.begin(const_cast<uint8_t *>(MAC_ADDR), LOCAL_IP, GATEWAY_IP, GATEWAY_IP, SUBNET_MASK);
  server.begin();
  discoveryUdp.begin(DISCOVERY_PORT);
}

// ============================================================================
// loop()
// ============================================================================

void loop() {
  handleAccept();
  serviceClients();
  serviceSerial();
  serviceDiscovery();

  if (qCount > 0) {
    QueuedCommand cmd = dequeue();
    executeCommand(cmd);
  }

  unsigned long now = millis();
  if (now - lastLinkCheck >= LINK_CHECK_INTERVAL_MS) {
    lastLinkCheck = now;
    checkLinkAndReinitIfNeeded();
  }

#if FORCE_PERIODIC_REINIT_MS > 0
  if (now - lastForceReinit >= (unsigned long)FORCE_PERIODIC_REINIT_MS) {
    lastForceReinit = now;
    DBGLN("Forced periodic Ethernet reinit");
    for (int i = 0; i < MAX_CLIENTS; i++) freeSlot(i);
    initEthernet();
  }
#endif
}

int findFreeSlot() {
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (!slotUsed[i]) return i;
  }
  return -1;
}

void freeSlot(int i) {
  if (slotUsed[i]) {
    clients[i].stop();
    slotUsed[i] = false;
    clientBufs[i].len = 0;
    clientBufs[i].overflowed = false;
    clientAuthed[i] = false;
    DBG("Client disconnected, slot ");
    DBGLN(i);
  }
}

void handleAccept() {
  EthernetClient newClient = server.accept();
  if (!newClient) return;

  int slot = findFreeSlot();
  if (slot < 0) {
    DBGLN("Rejecting client: no free slot");
    newClient.stop();
    return;
  }

  clients[slot] = newClient;
  slotUsed[slot] = true;
  clientBufs[slot].len = 0;
  clientBufs[slot].overflowed = false;
  clientAuthed[slot] = false;

  DBG("Client connected, slot ");
  DBGLN(slot);

  sendStateTo(slot);
  sendLabelsTo(slot);
  sendActiveTo(slot);
  sendNameTo(slot);
  sendSerialTo(slot);
  sendVersionTo(slot);
}

void serviceClients() {
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (!slotUsed[i]) continue;

    if (!clients[i].connected()) {
      freeSlot(i);
      continue;
    }

    while (clients[i].available()) {
      char c = (char)clients[i].read();
      handleIncomingByte(clientBufs[i], i, c);
    }
  }
}

// USB serial pseudo-client. Tracks Serial's DTR-based connect/disconnect
// edge the same way handleAccept()/freeSlot() track a TCP client's
// connect/disconnect, so a client opening/closing the serial port gets the
// same fresh-connect banner and auth reset a new TCP connection gets.
void serviceSerial() {
  bool nowConnected = (bool)Serial;
  bool justConnected = nowConnected && !serialConnected;
  bool justDisconnected = !nowConnected && serialConnected;
  // Updated before the banner sends below -- sendTo()/sendStateTo()/etc.
  // all check the serialConnected global themselves, so it must already
  // reflect the new state before they're called, or every one of them
  // silently no-ops on the very connect edge that's supposed to trigger
  // them (this was a real bug: DBGLN isn't gated by serialConnected so it
  // printed fine, but the six sendXTo() banner calls right after it did
  // nothing until the next edge).
  serialConnected = nowConnected;

  if (justConnected) {
    serialBuf.len = 0;
    serialBuf.overflowed = false;
    serialAuthed = false;
    DBGLN("Serial client connected");
    sendStateTo(SERIAL_CLIENT_IDX);
    sendLabelsTo(SERIAL_CLIENT_IDX);
    sendActiveTo(SERIAL_CLIENT_IDX);
    sendNameTo(SERIAL_CLIENT_IDX);
    sendSerialTo(SERIAL_CLIENT_IDX);
    sendVersionTo(SERIAL_CLIENT_IDX);
  } else if (justDisconnected) {
    DBGLN("Serial client disconnected");
    serialAuthed = false;
    serialBuf.len = 0;
    serialBuf.overflowed = false;
  }

  if (!serialConnected) return;

  while (Serial.available()) {
    char c = (char)Serial.read();
    handleIncomingByte(serialBuf, SERIAL_CLIENT_IDX, c);
  }
}

void handleIncomingByte(ClientBuffer &buf, int8_t clientIdx, char c) {
  if (c == '\r') return;

  if (c == '\n') {
    if (buf.overflowed) {
      QueuedCommand cmd;
      cmd.clientIdx = clientIdx;
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "line too long", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
      enqueue(cmd);
      buf.overflowed = false;
    } else if (buf.len > 0) {
      buf.data[buf.len] = '\0';
      parseAndEnqueue(clientIdx, buf.data);
    }
    buf.len = 0;
    return;
  }

  if (buf.overflowed) return;

  if (buf.len < CMD_BUF_LEN - 1) {
    buf.data[buf.len++] = c;
  } else {
    buf.overflowed = true;
    buf.len = 0;
  }
}

// Case-insensitive comparison of a NUL-terminated token against a known
// uppercase verb, without relying on strcasecmp (not universally available
// across RP2040 toolchain newlib configurations).
static bool tokenEquals(const char *token, const char *upperVerb) {
  size_t i = 0;
  for (; token[i] != '\0' && upperVerb[i] != '\0'; i++) {
    char t = token[i];
    if (t >= 'a' && t <= 'z') t -= 32;
    if (t != upperVerb[i]) return false;
  }
  return token[i] == '\0' && upperVerb[i] == '\0';
}

void parseAndEnqueue(int clientIdx, char *line) {
  // Tokenize on whitespace: verb first. Each branch below then pulls
  // exactly the arguments its own grammar needs via its own strtok(nullptr,
  // ...) calls -- there is no shared pre-fetched argument, so no branch can
  // accidentally consume a token another branch still needed.
  char *verb = strtok(line, " \t");

  QueuedCommand cmd;
  cmd.clientIdx = clientIdx;
  cmd.arg = 0;
  cmd.arg2 = 0;
  cmd.textArg[0] = '\0';

  if (verb == nullptr) {
    cmd.type = CMD_ERR;
    strncpy(cmd.errMsg, "empty command", sizeof(cmd.errMsg) - 1);
    cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    enqueue(cmd);
    return;
  }

  if (tokenEquals(verb, "SET")) {
    char *argStr = strtok(nullptr, " \t");
    if (argStr == nullptr) {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SET requires arg 1-6", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      // Validate argStr is a plain integer before calling atoi, so garbage
      // like "SET abc" is rejected rather than silently parsed as 0.
      bool numeric = true;
      for (size_t i = 0; argStr[i] != '\0'; i++) {
        if (argStr[i] < '0' || argStr[i] > '9') { numeric = false; break; }
      }
      long n = numeric ? atol(argStr) : -1;
      if (numeric && n >= 1 && n <= 6) {
        cmd.type = CMD_SET;
        cmd.arg = (int8_t)n;
      } else {
        cmd.type = CMD_ERR;
        strncpy(cmd.errMsg, "SET requires arg 1-6", sizeof(cmd.errMsg) - 1);
        cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
      }
    }
  } else if (tokenEquals(verb, "GET")) {
    cmd.type = CMD_GET;
  } else if (tokenEquals(verb, "PING")) {
    cmd.type = CMD_PING;
  } else if (tokenEquals(verb, "LABELS")) {
    cmd.type = CMD_GETLABELS;
  } else if (tokenEquals(verb, "NAME")) {
    cmd.type = CMD_GETNAME;
  } else if (tokenEquals(verb, "SERIAL")) {
    cmd.type = CMD_GETSERIAL;
  } else if (tokenEquals(verb, "VERSION")) {
    cmd.type = CMD_GETVERSION;
  } else if (tokenEquals(verb, "AUTH")) {
    // Password is a single whitespace-delimited token (no spaces allowed).
    char *argStr = strtok(nullptr, " \t");
    if (argStr == nullptr || argStr[0] == '\0') {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "AUTH requires password", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      cmd.type = CMD_AUTH;
      strncpy(cmd.textArg, argStr, TEXT_ARG_LEN - 1);
      cmd.textArg[TEXT_ARG_LEN - 1] = '\0';
    }
  } else if (tokenEquals(verb, "SETLABEL")) {
    // Antenna number, then label text, e.g. "SETLABEL 3 40m dipole". The
    // label text is the rest of the line, spaces included, so it is grabbed
    // as a single trailing token.
    char *argStr = strtok(nullptr, " \t");
    char *text = strtok(nullptr, "");

    bool numeric = argStr != nullptr;
    for (size_t i = 0; numeric && argStr[i] != '\0'; i++) {
      if (argStr[i] < '0' || argStr[i] > '9') { numeric = false; break; }
    }
    long n = numeric ? atol(argStr) : -1;

    if (!numeric || n < 1 || n > 6) {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SETLABEL needs n 1-6", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else if (text == nullptr || text[0] == '\0') {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "text required", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      cmd.type = CMD_SETLABEL;
      cmd.arg = (int8_t)n;
      strncpy(cmd.textArg, text, TEXT_ARG_LEN - 1);
      cmd.textArg[TEXT_ARG_LEN - 1] = '\0';
      // '|' is the LABELS reply delimiter; strip it so a label can never
      // corrupt the wire format.
      for (char *p = cmd.textArg; *p != '\0'; p++) {
        if (*p == '|') *p = '-';
      }
    }
  } else if (tokenEquals(verb, "SETACTIVE")) {
    // Antenna number, then a "0" or "1" flag.
    char *argStr = strtok(nullptr, " \t");
    char *flagStr = strtok(nullptr, " \t");

    bool numeric = argStr != nullptr;
    for (size_t i = 0; numeric && argStr[i] != '\0'; i++) {
      if (argStr[i] < '0' || argStr[i] > '9') { numeric = false; break; }
    }
    long n = numeric ? atol(argStr) : -1;

    if (!numeric || n < 1 || n > 6) {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SETACTIVE needs n 1-6", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else if (flagStr == nullptr || flagStr[1] != '\0' ||
               (flagStr[0] != '0' && flagStr[0] != '1')) {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SETACTIVE needs 0 or 1", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      cmd.type = CMD_SETACTIVE;
      cmd.arg = (int8_t)n;
      cmd.arg2 = (flagStr[0] == '1') ? 1 : 0;
    }
  } else if (tokenEquals(verb, "SETPASSWORD")) {
    // New password is a single whitespace-delimited token (no spaces
    // allowed).
    char *argStr = strtok(nullptr, " \t");
    if (argStr == nullptr || argStr[0] == '\0') {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SETPASSWORD needs text", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      cmd.type = CMD_SETPASSWORD;
      strncpy(cmd.textArg, argStr, TEXT_ARG_LEN - 1);
      cmd.textArg[TEXT_ARG_LEN - 1] = '\0';
    }
  } else if (tokenEquals(verb, "SETNAME")) {
    // Device name is the rest of the line, spaces included, e.g.
    // "SETNAME Marko 1".
    char *text = strtok(nullptr, "");
    if (text == nullptr || text[0] == '\0') {
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "SETNAME requires text", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    } else {
      cmd.type = CMD_SETNAME;
      strncpy(cmd.textArg, text, TEXT_ARG_LEN - 1);
      cmd.textArg[TEXT_ARG_LEN - 1] = '\0';
      for (char *p = cmd.textArg; *p != '\0'; p++) {
        if (*p == '|') *p = '-';
      }
    }
  } else {
    cmd.type = CMD_ERR;
    strncpy(cmd.errMsg, "unknown command", sizeof(cmd.errMsg) - 1);
    cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
  }

  if (!enqueue(cmd)) {
    // Queue is full (very rare: CMD_QUEUE_LEN >= MAX_CLIENTS, one command
    // per client per pass). Tell the client directly rather than blocking.
    sendTo(clientIdx, "ERR server busy");
  }
}

bool enqueue(const QueuedCommand &cmd) {
  if (qCount >= CMD_QUEUE_LEN) return false;
  cmdQueue[qTail] = cmd;
  qTail = (qTail + 1) % CMD_QUEUE_LEN;
  qCount++;
  return true;
}

QueuedCommand dequeue() {
  QueuedCommand cmd = cmdQueue[qHead];
  qHead = (qHead + 1) % CMD_QUEUE_LEN;
  qCount--;
  return cmd;
}

// Per-connection auth check that works for both a TCP slot index and
// SERIAL_CLIENT_IDX, since serialAuthed isn't part of clientAuthed[].
bool isAuthed(int8_t idx) {
  return idx == SERIAL_CLIENT_IDX ? serialAuthed : clientAuthed[idx];
}

void executeCommand(const QueuedCommand &cmd) {
  switch (cmd.type) {
    case CMD_SET:
      if (!antennaActive[cmd.arg - 1]) {
        // Refuse to energize a port an admin has flagged as having nothing
        // connected -- this is the whole point of the active flag.
        sendTo(cmd.clientIdx, "ERR antenna not active");
        break;
      }
      doSwitch(cmd.arg);
      broadcastState();
      break;
    case CMD_GET:
      sendStateTo(cmd.clientIdx);
      break;
    case CMD_PING:
      sendTo(cmd.clientIdx, "PONG");
      break;
    case CMD_GETLABELS:
      sendLabelsTo(cmd.clientIdx);
      sendActiveTo(cmd.clientIdx);
      break;
    case CMD_AUTH:
      if (strcmp(cmd.textArg, adminPassword) == 0) {
        if (cmd.clientIdx == SERIAL_CLIENT_IDX) serialAuthed = true;
        else clientAuthed[cmd.clientIdx] = true;
        sendTo(cmd.clientIdx, "AUTHOK");
      } else {
        if (cmd.clientIdx == SERIAL_CLIENT_IDX) serialAuthed = false;
        else clientAuthed[cmd.clientIdx] = false;
        sendTo(cmd.clientIdx, "AUTHERR bad password");
      }
      break;
    case CMD_SETLABEL:
      if (!isAuthed(cmd.clientIdx)) {
        sendTo(cmd.clientIdx, "ERR not authorized");
        break;
      }
      setLabel(cmd.arg, cmd.textArg);
      broadcastLabels();
      break;
    case CMD_SETACTIVE:
      if (!isAuthed(cmd.clientIdx)) {
        sendTo(cmd.clientIdx, "ERR not authorized");
        break;
      }
      setActive(cmd.arg, cmd.arg2 != 0);
      broadcastActive();
      break;
    case CMD_SETPASSWORD:
      if (!isAuthed(cmd.clientIdx)) {
        sendTo(cmd.clientIdx, "ERR not authorized");
        break;
      }
      setAdminPassword(cmd.textArg);
      sendTo(cmd.clientIdx, "PWOK");
      break;
    case CMD_GETNAME:
      sendNameTo(cmd.clientIdx);
      break;
    case CMD_SETNAME:
      if (!isAuthed(cmd.clientIdx)) {
        sendTo(cmd.clientIdx, "ERR not authorized");
        break;
      }
      setDeviceName(cmd.textArg);
      broadcastName();
      break;
    case CMD_GETSERIAL:
      sendSerialTo(cmd.clientIdx);
      break;
    case CMD_GETVERSION:
      sendVersionTo(cmd.clientIdx);
      break;
    case CMD_ERR: {
      char msg[32];
      snprintf(msg, sizeof(msg), "ERR %s", cmd.errMsg);
      sendTo(cmd.clientIdx, msg);
      break;
    }
  }
}

// Break-before-make relay sequencing. This is the one place in the firmware
// with an intentional blocking delay(); it is bounded (~BREAK_BEFORE_MAKE_MS)
// and, because loop() only ever dequeues and executes one command at a time,
// no other command can begin executing until this one finishes -- so two
// switch sequences can never interleave or overlap.
void doSwitch(int8_t n) {
  if (n == currentState) {
    // Re-selecting the already-active antenna is a documented no-op: no
    // relay is touched, but the caller still broadcasts STATE as a
    // confirmation to all clients.
    return;
  }

  // currentState == 0 only at boot, before any relay has been energized yet
  // (see setup()); there is nothing to de-energize in that case.
  if (currentState != 0) {
    digitalWrite(RELAY_PINS[currentState - 1], HIGH);
    delay(BREAK_BEFORE_MAKE_MS);
  }

  digitalWrite(RELAY_PINS[n - 1], LOW);

  DBG("Switched to antenna ");
  DBGLN(n);

  currentState = n;
}

void sendTo(int i, const char *msg) {
  if (i == SERIAL_CLIENT_IDX) {
    if (!serialConnected) return;
    // Native USB CDC write: like the TCP clients[i].print() below, this can
    // block if the host isn't draining fast enough. Accepted as the same
    // pragmatic risk level the firmware already takes on the TCP side,
    // rather than adding availableForWrite() bookkeeping for one more
    // output path.
    Serial.print(msg);
    Serial.print("\n");
    return;
  }
  if (!slotUsed[i]) return;
  if (!clients[i].connected()) return;
  clients[i].print(msg);
  clients[i].print("\n");
}

void sendStateTo(int i) {
  char msg[16];
  snprintf(msg, sizeof(msg), "STATE %d", currentState);
  sendTo(i, msg);
}

void broadcastState() {
  char msg[16];
  snprintf(msg, sizeof(msg), "STATE %d", currentState);
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (slotUsed[i]) sendTo(i, msg);
  }
  if (serialConnected) sendTo(SERIAL_CLIENT_IDX, msg);
}

// ============================================================================
// Device config: labels, active flags, admin password, device name
// (flash-backed EEPROM)
// ============================================================================
//
// EEPROM layout: [magic byte][6 labels][6 active flags][password][device
// name], written and read as one contiguous blob. Writes are infrequent
// (manual admin actions), so there's no need to track dirty sub-ranges --
// every change just rewrites the whole blob.

void loadDeviceConfig() {
  EEPROM.begin(EEPROM_SIZE);

  if (EEPROM.read(0) != EEPROM_MAGIC_BYTE) {
    DBGLN("No stored device config found, writing defaults");
    for (int i = 0; i < 6; i++) {
      snprintf(antennaLabels[i], LABEL_BUF_LEN, "Antenna %d", i + 1);
      antennaActive[i] = true;
    }
    strncpy(adminPassword, DEFAULT_ADMIN_PASSWORD, PASSWORD_BUF_LEN - 1);
    adminPassword[PASSWORD_BUF_LEN - 1] = '\0';
    strncpy(deviceName, DEFAULT_DEVICE_NAME, DEVICE_NAME_BUF_LEN - 1);
    deviceName[DEVICE_NAME_BUF_LEN - 1] = '\0';
    saveDeviceConfig();
    return;
  }

  int addr = 1;
  for (int i = 0; i < 6; i++) {
    for (int j = 0; j < LABEL_BUF_LEN; j++) {
      antennaLabels[i][j] = (char)EEPROM.read(addr++);
    }
    antennaLabels[i][LABEL_BUF_LEN - 1] = '\0';  // guard against corrupt flash
  }
  for (int i = 0; i < 6; i++) {
    antennaActive[i] = EEPROM.read(addr++) != 0;
  }
  for (int j = 0; j < PASSWORD_BUF_LEN; j++) {
    adminPassword[j] = (char)EEPROM.read(addr++);
  }
  adminPassword[PASSWORD_BUF_LEN - 1] = '\0';  // guard against corrupt flash
  for (int j = 0; j < DEVICE_NAME_BUF_LEN; j++) {
    deviceName[j] = (char)EEPROM.read(addr++);
  }
  deviceName[DEVICE_NAME_BUF_LEN - 1] = '\0';  // guard against corrupt flash
}

void saveDeviceConfig() {
  EEPROM.write(0, EEPROM_MAGIC_BYTE);
  int addr = 1;
  for (int i = 0; i < 6; i++) {
    for (int j = 0; j < LABEL_BUF_LEN; j++) {
      EEPROM.write(addr++, antennaLabels[i][j]);
    }
  }
  for (int i = 0; i < 6; i++) {
    EEPROM.write(addr++, antennaActive[i] ? 1 : 0);
  }
  for (int j = 0; j < PASSWORD_BUF_LEN; j++) {
    EEPROM.write(addr++, adminPassword[j]);
  }
  for (int j = 0; j < DEVICE_NAME_BUF_LEN; j++) {
    EEPROM.write(addr++, deviceName[j]);
  }
  EEPROM.commit();
}

void setLabel(int8_t n, const char *text) {
  if (n < 1 || n > 6) return;
  strncpy(antennaLabels[n - 1], text, LABEL_BUF_LEN - 1);
  antennaLabels[n - 1][LABEL_BUF_LEN - 1] = '\0';
  saveDeviceConfig();
}

void setActive(int8_t n, bool active) {
  if (n < 1 || n > 6) return;
  antennaActive[n - 1] = active;
  saveDeviceConfig();
}

void setAdminPassword(const char *newPassword) {
  strncpy(adminPassword, newPassword, PASSWORD_BUF_LEN - 1);
  adminPassword[PASSWORD_BUF_LEN - 1] = '\0';
  saveDeviceConfig();
}

void setDeviceName(const char *text) {
  strncpy(deviceName, text, DEVICE_NAME_BUF_LEN - 1);
  deviceName[DEVICE_NAME_BUF_LEN - 1] = '\0';
  saveDeviceConfig();
}

// Builds "LABELS <l1>|<l2>|<l3>|<l4>|<l5>|<l6>".
void buildLabelsMessage(char *out, size_t outLen) {
  strncpy(out, "LABELS ", outLen);
  out[outLen - 1] = '\0';
  size_t pos = strlen(out);

  for (int i = 0; i < 6; i++) {
    size_t labLen = strlen(antennaLabels[i]);
    if (pos + labLen + 2 > outLen) break;  // +1 possible '|', +1 NUL
    memcpy(out + pos, antennaLabels[i], labLen);
    pos += labLen;
    if (i < 5) out[pos++] = '|';
    out[pos] = '\0';
  }
}

void sendLabelsTo(int i) {
  char msg[160];
  buildLabelsMessage(msg, sizeof(msg));
  sendTo(i, msg);
}

void broadcastLabels() {
  char msg[160];
  buildLabelsMessage(msg, sizeof(msg));
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (slotUsed[i]) sendTo(i, msg);
  }
  if (serialConnected) sendTo(SERIAL_CLIENT_IDX, msg);
}

// Builds "ACTIVE <a1>|<a2>|<a3>|<a4>|<a5>|<a6>", each ai a "0" or "1".
void buildActiveMessage(char *out, size_t outLen) {
  strncpy(out, "ACTIVE ", outLen);
  out[outLen - 1] = '\0';
  size_t pos = strlen(out);

  for (int i = 0; i < 6; i++) {
    if (pos + 3 > outLen) break;  // 1 digit + possible '|' + NUL
    out[pos++] = antennaActive[i] ? '1' : '0';
    if (i < 5) out[pos++] = '|';
    out[pos] = '\0';
  }
}

void sendActiveTo(int i) {
  char msg[32];
  buildActiveMessage(msg, sizeof(msg));
  sendTo(i, msg);
}

void broadcastActive() {
  char msg[32];
  buildActiveMessage(msg, sizeof(msg));
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (slotUsed[i]) sendTo(i, msg);
  }
  if (serialConnected) sendTo(SERIAL_CLIENT_IDX, msg);
}

void sendNameTo(int i) {
  char msg[8 + DEVICE_NAME_BUF_LEN];
  snprintf(msg, sizeof(msg), "NAME %s", deviceName);
  sendTo(i, msg);
}

void broadcastName() {
  char msg[8 + DEVICE_NAME_BUF_LEN];
  snprintf(msg, sizeof(msg), "NAME %s", deviceName);
  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (slotUsed[i]) sendTo(i, msg);
  }
  if (serialConnected) sendTo(SERIAL_CLIENT_IDX, msg);
}

// deviceSerial is derived from MAC_ADDR at boot and never changes at
// runtime, so unlike labels/active/name there is no SETSERIAL and no
// broadcast -- just a query, pushed once on connect and answered on
// request, so a client that reached this device by manually-added IP
// (not discovery) still learns its serial.
void sendSerialTo(int i) {
  char msg[8 + sizeof(deviceSerial)];
  snprintf(msg, sizeof(msg), "SERIAL %s", deviceSerial);
  sendTo(i, msg);
}

// FIRMWARE_VERSION is a compile-time constant, so like serial there is no
// SETVERSION and no broadcast -- just a query, pushed once on connect and
// answered on request, so a client that reached this device by
// manually-added IP (not discovery) still learns its firmware version.
void sendVersionTo(int i) {
  char msg[8 + sizeof(FIRMWARE_VERSION)];
  snprintf(msg, sizeof(msg), "VERSION %s", FIRMWARE_VERSION);
  sendTo(i, msg);
}

// ============================================================================
// UDP discovery responder
// ============================================================================

void serviceDiscovery() {
  int packetSize = discoveryUdp.parsePacket();
  if (packetSize <= 0) return;

  char buf[32];
  int len = discoveryUdp.read(buf, sizeof(buf) - 1);
  if (len <= 0) return;
  buf[len] = '\0';

  // Ignore anything that isn't our exact discovery request, so this socket
  // doesn't respond to arbitrary UDP traffic on the port.
  if (strcmp(buf, DISCOVERY_MAGIC) != 0) return;

  char reply[16 + DEVICE_NAME_BUF_LEN + sizeof(deviceSerial) + sizeof(FIRMWARE_VERSION) + 8];
  snprintf(reply, sizeof(reply), "ANTSWITCH %s|%s|%s|%d",
           deviceName, deviceSerial, FIRMWARE_VERSION, TCP_PORT);

  discoveryUdp.beginPacket(discoveryUdp.remoteIP(), discoveryUdp.remotePort());
  discoveryUdp.write(reply);
  discoveryUdp.endPacket();
}

// ============================================================================
// Link supervision
// ============================================================================

void checkLinkAndReinitIfNeeded() {
  EthernetLinkStatus status = Ethernet.linkStatus();

  // LinkStatus() only reflects the PHY; "Unknown" means the library/chip
  // combination doesn't support reading it, in which case we can't detect
  // link loss this way -- rely on FORCE_PERIODIC_REINIT_MS instead if needed.
  if (status == LinkOFF) {
    DBGLN("Link down detected, reinitializing Ethernet...");
    for (int i = 0; i < MAX_CLIENTS; i++) freeSlot(i);
    initEthernet();
    DBGLN("Ethernet reinit complete");
  }
}

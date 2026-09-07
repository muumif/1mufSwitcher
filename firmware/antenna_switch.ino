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
#define W5500_RST_PIN  20
#define SPI_SCLK_PIN   18
#define SPI_MISO_PIN   16
#define SPI_MOSI_PIN   19
// GP21 (INT) is intentionally unused by this firmware; may be left unconnected.

// --- Relays ---
// IN1..IN6 on the relay board, active-LOW (LOW = relay energized/ON).
static const uint8_t RELAY_PINS[6] = {2, 3, 4, 5, 6, 7};
#define BREAK_BEFORE_MAKE_MS 50

// Antenna selected automatically on every boot/reset. There is no "all off"
// state in this protocol: exactly one antenna is always selected.
#define DEFAULT_BOOT_ANTENNA 1

// --- TCP server ---
// The W5500 has 8 hardware sockets total. One is permanently reserved by the
// listening EthernetServer, leaving 7 sockets available for connected clients.
#define MAX_CLIENTS 7
#define CMD_BUF_LEN 32
#define CMD_QUEUE_LEN 8   // >= MAX_CLIENTS so one full read-pass can't overflow it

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
  #define DBG(x) Serial.print(x)
  #define DBGLN(x) Serial.println(x)
#else
  #define DBG(x)
  #define DBGLN(x)
#endif

// ============================================================================
// Data structures
// ============================================================================

enum CmdType : uint8_t { CMD_SET, CMD_GET, CMD_PING, CMD_ERR };

struct QueuedCommand {
  int8_t clientIdx;
  CmdType type;
  int8_t arg;
  char errMsg[24];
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

QueuedCommand cmdQueue[CMD_QUEUE_LEN];
uint8_t qHead = 0, qTail = 0, qCount = 0;

// 0 is a boot-only sentinel meaning "no relay energized yet"; it is never a
// valid SET argument and is never reported to clients once setup() finishes.
int8_t currentState = 0;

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
void handleIncomingByte(int i, char c);
void parseAndEnqueue(int clientIdx, char *line);
bool enqueue(const QueuedCommand &cmd);
QueuedCommand dequeue();
void executeCommand(const QueuedCommand &cmd);
void doSwitch(int8_t n);
void sendTo(int i, const char *msg);
void sendStateTo(int i);
void broadcastState();
void checkLinkAndReinitIfNeeded();

// ============================================================================
// setup()
// ============================================================================

void setup() {
  // Safe boot: relays must be driven off before anything else runs, so the
  // AT-16 never sees a floating/undefined control line as "selected".
  safeAllRelaysOff();

#if DEBUG_SERIAL
  Serial.begin(115200);
  unsigned long serialWaitStart = millis();
  while (!Serial && millis() - serialWaitStart < 2000) {
    // brief, bounded wait for USB CDC enumeration; never blocks forever
  }
  DBGLN("Antenna Switch Controller booting...");
#endif

  // Select the default antenna before the network comes up, so no client can
  // ever observe the boot-only currentState==0 sentinel. currentState is
  // still 0 here, so doSwitch() energizes DEFAULT_BOOT_ANTENNA directly with
  // no de-energize step (nothing else is active yet).
  doSwitch(DEFAULT_BOOT_ANTENNA);

  initEthernet();

  for (int i = 0; i < MAX_CLIENTS; i++) {
    slotUsed[i] = false;
    clientBufs[i].len = 0;
    clientBufs[i].overflowed = false;
  }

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
}

// ============================================================================
// loop()
// ============================================================================

void loop() {
  handleAccept();
  serviceClients();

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

  DBG("Client connected, slot ");
  DBGLN(slot);

  sendStateTo(slot);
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
      handleIncomingByte(i, c);
    }
  }
}

void handleIncomingByte(int i, char c) {
  ClientBuffer &buf = clientBufs[i];

  if (c == '\r') return;

  if (c == '\n') {
    if (buf.overflowed) {
      QueuedCommand cmd;
      cmd.clientIdx = i;
      cmd.type = CMD_ERR;
      strncpy(cmd.errMsg, "line too long", sizeof(cmd.errMsg) - 1);
      cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
      enqueue(cmd);
      buf.overflowed = false;
    } else if (buf.len > 0) {
      buf.data[buf.len] = '\0';
      parseAndEnqueue(i, buf.data);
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
  // Tokenize on whitespace: verb, then optional argument.
  char *verb = strtok(line, " \t");
  char *argStr = strtok(nullptr, " \t");

  QueuedCommand cmd;
  cmd.clientIdx = clientIdx;

  if (verb == nullptr) {
    cmd.type = CMD_ERR;
    strncpy(cmd.errMsg, "empty command", sizeof(cmd.errMsg) - 1);
    cmd.errMsg[sizeof(cmd.errMsg) - 1] = '\0';
    enqueue(cmd);
    return;
  }

  if (tokenEquals(verb, "SET")) {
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

void executeCommand(const QueuedCommand &cmd) {
  switch (cmd.type) {
    case CMD_SET:
      doSwitch(cmd.arg);
      broadcastState();
      break;
    case CMD_GET:
      sendStateTo(cmd.clientIdx);
      break;
    case CMD_PING:
      sendTo(cmd.clientIdx, "PONG");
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

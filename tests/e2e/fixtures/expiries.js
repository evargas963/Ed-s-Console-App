const { mockPriceSocket, expiryLabel } = require("./price_socket");

// The expiry list as server.expiries produces it for the page's socket: each listed expiry
// (Schwab's expirationDate as sent), Schwab's
// daysToExpiration as sent (`daysToExpiration`, null when not sent), each expiry's date text
// (`expiries_text`, MM/DD/YYYY) and days text ("<n>DTE", null when not sent), and a reason only when none is listed.
function expiriesAnswer(expiries, dte = {}) {
  const sent = Object.fromEntries(expiries.map((e) => [e, e in dte ? dte[e] : null]));
  return {
    expiries: expiries,
    daysToExpiration: sent,
    expiries_text: Object.fromEntries(expiries.map((e) => [e, expiryLabel(e)])),
    daysToExpiration_text: Object.fromEntries(
      expiries.map((e) => [e, sent[e] === null ? null : sent[e] + "DTE"]),
    ),
    reason: expiries.length ? null : "no expiry listed in the published chain",
  };
}
// The page's socket stood in for, sending that list for the selected ticker on each subscribe, and
// the `panels` it names (mockPriceSocket)
function pushExpiries(page, expiries, dte, panels) {
  return mockPriceSocket(page, [], expiriesAnswer(expiries, dte), panels);
}
module.exports = { expiriesAnswer, pushExpiries };

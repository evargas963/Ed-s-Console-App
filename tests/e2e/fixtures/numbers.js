/**
 * A number as the screen shows it, worked here apart from the program (numeric_contract).
 *
 * `decimals(n, places)` rounds the decimal digits the number was sent with (its shortest form,
 * String(n): Schwab's 0.595 is 0.595, never the binary 0.59499...), a half away from zero, as a
 * bank rounds (operator, message 28: "the most precise data from Schwab but then on the screen
 * only two decimal points"). Number.prototype.toFixed rounds the binary value, so 0.595 gave
 * "0.59" where the program serves "0.60". The decimal point is moved in the digits' own text
 * (its exponent), so the half is exact before it is rounded.
 */

function decimals(n, places) {
  const [digits, exponent = "0"] = String(Math.abs(Number(n))).split("e");
  const whole = Math.round(Number(digits + "e" + (Number(exponent) + places)));
  const shown = (whole / 10 ** places).toFixed(places);
  return Number(n) < 0 || Object.is(Number(n), -0) ? "-" + shown : shown;
}

/** A served text as the screen shows it: a dash where it is not known (ed-core.js, orDash). */
function dash(text) {
  return text === null ? "-" : text;
}

module.exports = { decimals, dash };

/* The page's one formatter (AGENTS.md rule 4, operator 2026-12-08 message 83): a served value
   becomes its screen text here, the industry's way, with the browser's Intl (ECMA-402) in Central
   Time. It reads no clock (ESLint refuses Date.now here) and makes no value: each function takes
   one served value and returns its text, or null for a value never received. */
(function () {
  "use strict";

  var CT = "America/Chicago";
  var CLOCK = new Intl.DateTimeFormat("en-US", {
    timeZone: CT,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
  var DAY = new Intl.DateTimeFormat("en-US", {
    timeZone: CT,
    weekday: "short",
    month: "short",
    day: "2-digit",
  });

  // an instant (seconds since the epoch) to the second, as the header's clock shows it:
  // "14:01:02 CT"
  function clock(seconds) {
    return seconds == null ? null : CLOCK.format(new Date(seconds * 1000)) + " CT";
  }

  // an instant's Central Time day, as the header shows it: "Sat, Nov 14"
  function day(seconds) {
    return seconds == null ? null : DAY.format(new Date(seconds * 1000));
  }

  var COUNT = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

  // a count of whole things (contracts), its thousands grouped: "6,217"
  function count(n) {
    return n == null ? null : COUNT.format(n);
  }

  var PRICE = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  // a price, or a volatility in percent, to the cent: "758.40"
  function price(n) {
    return n == null ? null : PRICE.format(n);
  }

  // a change's text, its sign shown (docs/STYLE.md, the sign): one that rounds to zero keeps its
  // direction, "-0.00", and exactly 0 has none, "0.00"
  function signed(options) {
    var zero = new Intl.NumberFormat("en-US", options).format(0);
    var moved = new Intl.NumberFormat("en-US", Object.assign({ signDisplay: "always" }, options));
    return function (n) {
      if (n == null) return null;
      return n === 0 ? zero : moved.format(n);
    };
  }

  // a count that says which way (contracts bought less sold): "+1,240", "-36"
  var flow = signed({ maximumFractionDigits: 0 });

  var SHARE = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  // a share of a whole, 0 to 1, to two decimals: "0.22"
  function share(x) {
    return x == null ? null : SHARE.format(x);
  }

  var PERCENT = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 0 });

  // a ratio as a whole percent, a part of a whole or more than it: "83%", "168%"
  function percent(x) {
    return x == null ? null : PERCENT.format(x);
  }

  // percentage points added or taken away, to a tenth: "+2.9", "-0.4"
  var points = signed({ minimumFractionDigits: 1, maximumFractionDigits: 1 });

  var TENTH = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  });

  // a size with no direction (a standard error), to a tenth: "0.3"
  function tenth(n) {
    return n == null ? null : TENTH.format(n);
  }

  // a change Schwab sent in percent, to two decimals: "+0.57%", "-1.25%"
  var change = signed({
    style: "unit",
    unit: "percent",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  window.EdFormat = {
    clock: clock,
    day: day,
    count: count,
    price: price,
    flow: flow,
    share: share,
    percent: percent,
    points: points,
    tenth: tenth,
    change: change,
  };
})();

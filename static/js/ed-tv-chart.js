/* Ed Console — the ONE TradingView-style chart (window.EdTvChart). PRESENTATION ONLY.

   Engine: TradingView Lightweight Charts 5.2.1 (Apache-2.0), vendored unmodified at
   /static/vendor/lightweight-charts/. Its license asks for a link to tradingview.com;
   `attributionLogo: true` renders that link on every chart.

   The operator's chart standard (interactions mirror TradingView), measured
   against the library on real SPY bars before use:
     - plot drag pans BOTH ways. The library pans price vertically only once the price scale is
       out of auto-fit; TradingView turns auto-fit off the moment you drag vertically. The two
       gaps are closed below (installVerticalPan, installPriceAxisWheel) -- everything else is
       the library's own.
     - price-axis drag or wheel rescales price, time-axis drag rescales time, double-click an
       axis resets it, Alt+R resets everything, the wheel over the plot zooms time.
     - the crosshair follows the mouse; the readout BOX appears only on click (pinned, with a
       close control) -- never a hover tooltip.
   Every number drawn here is the server's (bars from the bars and forming panels, levels from the
   levels panel + the terrain panel). Choosing WHICH levels to draw (the nearest few inside the visible range) and
   placing a 1m series point on the bar that contains it are presentation, not computation. */
(function () {
  "use strict";
  var LWC = window.LightweightCharts;

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;
  // a theme token's value (static/css/ed-tokens.css, in the page's head)
  function tok(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function alpha(hex, a) {
    var m = /^#([0-9a-f]{6})$/i.exec(String(hex).trim());
    if (!m) return hex;
    var n = parseInt(m[1], 16);
    return "rgba(" + (n >> 16) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }
  function palette() {
    return {
      bg: tok("--ed-panel"),
      text: tok("--ed-ink-2"),
      ink: tok("--ed-ink"),
      grid: tok("--ed-edge-soft"),
      edge: tok("--ed-edge"),
      up: tok("--ed-pos"),
      down: tok("--ed-neg"),
      accent: tok("--ed-accent"),
      accent2: tok("--ed-accent-2"),
      warn: tok("--ed-warn"),
      stale: tok("--ed-stale"),
      ink3: tok("--ed-ink-3"),
      research: tok("--ed-research"),
    };
  }
  var pref = window.EdShell.pref,
    setPref = window.EdShell.setPref; // the viewer's own settings

  var TF_SECONDS = { 1: 60, 3: 180, 5: 300, 15: 900, 30: 1800, 60: 3600, D: 86400 };
  var LEVEL_TITLE_W = 150; // px along the pane's right edge where the level lines' titles are drawn
  var LEVEL_LABEL_GAP = 18; // px: a level label's height; closer labels would overlap
  var HIT_PX = 4; // px: how near a click a heatmap row drawn thinner than that still counts
  var PROFILE_FRAC = 0.16; // the volume profile's share of the pane's width, from the left edge
  var DOT_MAX_R = 19; // px: a profile dot's radius at full strength
  // event callouts sit in a strip above the candles: rows of numbers (and their labels) from
  // CALLOUT_TOP, CALLOUT_ROW apart, CALLOUT_ROWS rows; the price scale keeps the strip clear
  var CALLOUT_TOP = 50,
    CALLOUT_ROW = 28,
    CALLOUT_ROWS = 2,
    CALLOUT_R = 11;

  // ---- series primitives (drawn inside the pane, under/over the candles) ----
  // The hooks every layer here shares (lightweight-charts' series primitive): one pane view that
  // draws `renderer` at `zOrder`, and the series and its redraw request once attached (a layer is
  // never detached: the page detaches none and removes no series, so the library's optional
  // `detached` hook is not given).
  function primitive(self, renderer, zOrder) {
    var view = {
      renderer: function () {
        return renderer;
      },
      zOrder: function () {
        return zOrder;
      },
    };
    self.attached = function (p) {
      self._series = p.series;
      self._req = p.requestUpdate;
    };
    self.updateAllViews = function () {};
    self.paneViews = function () {
      return [view];
    };
  }
  // A horizontal band between two prices across the whole pane (value area).
  function BandPrimitive() {
    var self = this;
    this._series = null;
    this._lo = null;
    this._hi = null;
    this._fill = "rgba(61,139,253,.08)";
    this._req = null;
    var renderer = {
      draw: function (target) {
        if (self._series == null || self._lo == null || self._hi == null) return;
        var y1 = self._series.priceToCoordinate(self._hi),
          y2 = self._series.priceToCoordinate(self._lo);
        if (y1 == null || y2 == null) return;
        target.useBitmapCoordinateSpace(function (s) {
          var top = Math.min(y1, y2) * s.verticalPixelRatio,
            h = Math.abs(y2 - y1) * s.verticalPixelRatio;
          s.context.fillStyle = self._fill;
          s.context.fillRect(0, top, s.bitmapSize.width, h);
        });
      },
    };
    primitive(self, renderer, "bottom");
    this.set = function (lo, hi, fill) {
      self._lo = lo;
      self._hi = hi;
      if (fill) self._fill = fill;
      if (self._req) self._req();
    };
  }
  // Values at prices on the price axis, drawn from the pane's right edge (a GEX profile: signed
  // bars, or bubbles sized by magnitude) or its left edge (the volume profile). rows: [{price,
  // value, color}] and `scale`, the served largest |value| (the full band); with `fit` the rows'
  // prices join the auto-fit so every row is on screen. Scaling to the pane is drawing; the values
  // and the scale are served.
  function ProfilePrimitive(side, frac, fit, z) {
    var self = this;
    this._series = null;
    this._req = null;
    this.rows = [];
    this.scale = null;
    this.style = "bars";
    this.frac = frac;
    this.sel = null;
    this.mark = null;
    var renderer = {
      draw: function (target) {
        if (!self._series || !self.rows.length || !self.scale) return;
        var mx = self.scale;
        target.useBitmapCoordinateSpace(function (s) {
          var c = s.context,
            hr = s.horizontalPixelRatio,
            vr = s.verticalPixelRatio,
            W = s.bitmapSize.width,
            band = W * self.frac;
          var ys = self.rows.map(function (r) {
            return self._series.priceToCoordinate(r.price);
          });
          var gap = Infinity;
          ys.filter(function (y) {
            return y != null;
          })
            .sort(function (a, b) {
              return a - b;
            })
            .forEach(function (y, i, a) {
              if (i && a[i] - a[i - 1] > 0) gap = Math.min(gap, a[i] - a[i - 1]);
            });
          var th = Math.max(1, Math.min(8, isFinite(gap) ? gap * 0.7 : 8)) * vr;
          self.rows.forEach(function (r, i) {
            if (ys[i] == null) return;
            var y = ys[i] * vr,
              f = window.EdDraw.strength(r.value, mx); // unknown: no mark
            c.fillStyle = r.color;
            c.globalAlpha = 0.85;
            if (f != null && self.style === "bubbles") {
              var rad = DOT_MAX_R * Math.sqrt(f) * hr; // a dot's area is its strength
              c.beginPath();
              c.arc(W - band / 2, y, rad, 0, 2 * Math.PI);
              c.globalAlpha = 0.55;
              c.fill();
            } else if (f != null) {
              c.fillRect(side === "left" ? 0 : W - f * band, y - th / 2, f * band, th);
            }
            if (self.sel != null && r.price === self.sel) {
              c.globalAlpha = 1;
              c.strokeStyle = r.color;
              c.lineWidth = Math.max(1, hr);
              c.strokeRect(W - band, y - th / 2 - 2 * vr, band, th + 4 * vr);
            }
            c.globalAlpha = 1;
          });
          // one marked price across the band, named (the volume profile's served POC)
          var mk = self.mark,
            my = mk && self._series.priceToCoordinate(mk.price);
          if (my != null) {
            var x0 = side === "left" ? 0 : W - band;
            c.fillStyle = mk.color;
            c.fillRect(x0, my * vr - hr, band, 2 * vr);
            c.font = "600 " + Math.round(11 * vr) + "px " + tok("--ed-sans");
            c.textBaseline = "bottom";
            c.textAlign = side === "left" ? "left" : "right";
            c.fillText(mk.label, side === "left" ? x0 + 4 * hr : W - 4 * hr, my * vr - 3 * vr);
          }
        });
      },
    };
    primitive(self, renderer, z);
    this.autoscaleInfo = function () {
      if (!fit || !self.rows.length) return null;
      var ps = self.rows.map(function (r) {
        return r.price;
      });
      return {
        priceRange: { minValue: Math.min.apply(null, ps), maxValue: Math.max.apply(null, ps) },
      };
    };
    this.set = function (rows, scale, style, mark) {
      self.rows = rows;
      self.scale = scale;
      if (style) self.style = style;
      self.mark = mark;
      if (self._req) self._req();
    };
    this.select = function (price) {
      self.sel = price;
      if (self._req) self._req();
    };
    // the row nearest a pane point, when the point is inside the profile band
    this.rowAt = function (x, y, paneWidth) {
      if (!self._series || !self.rows.length || x < paneWidth * (1 - self.frac)) return null;
      var best = null,
        bd = Infinity;
      self.rows.forEach(function (r) {
        var ry = self._series.priceToCoordinate(r.price);
        if (ry == null) return;
        var d = Math.abs(ry - y);
        if (d < bd) {
          bd = d;
          best = r;
        }
      });
      return bd <= 12 ? best : null;
    };
  }
  // Served price zones across the pane: [{lo, hi, color, label}], each a shaded band with its
  // edges and label, where it falls in the price range the candles set (a zone far from price does
  // not widen the scale: SPY's zones at 750 and 800 would flatten its candles).
  function ZonesPrimitive() {
    var self = this;
    this._series = null;
    this._req = null;
    this.zones = [];
    var renderer = {
      draw: function (target) {
        if (!self._series || !self.zones.length) return;
        target.useBitmapCoordinateSpace(function (s) {
          var c = s.context,
            vr = s.verticalPixelRatio,
            hr = s.horizontalPixelRatio,
            W = s.bitmapSize.width;
          self.zones.forEach(function (z) {
            var y1 = self._series.priceToCoordinate(z.hi),
              y2 = self._series.priceToCoordinate(z.lo);
            if (y1 == null || y2 == null) return;
            var top = Math.min(y1, y2) * vr,
              h = Math.max(1, Math.abs(y2 - y1) * vr);
            c.fillStyle = alpha(z.color, 0.13);
            c.fillRect(0, top, W, h);
            c.fillStyle = alpha(z.color, 0.6);
            c.fillRect(0, top, W, Math.max(1, vr));
            c.fillRect(0, top + h - Math.max(1, vr), W, Math.max(1, vr));
            // the label sits inside its band, below the legend line (28px) when the band's top is above it
            if (z.label) {
              c.fillStyle = z.color;
              c.font = Math.round(11 * vr) + "px " + tok("--ed-sans");
              c.fillText(
                z.label,
                6 * hr,
                Math.min(Math.max(top, 28 * vr) + 12 * vr, top + h - 3 * vr),
              );
            }
          });
        });
      },
    };
    primitive(self, renderer, "bottom");
    this.set = function (zones) {
      self.zones = zones.filter(function (z) {
        return isFinite(z.lo) && isFinite(z.hi);
      });
      if (self._req) self._req();
    };
  }
  // Numbered event callouts, as the reference draws them: in the strip above the candles each
  // event's number in a circle with its boxed label beside it (turned left before the level titles
  // along the pane's right edge, LEVEL_TITLE_W wide), at its bar in the first of CALLOUT_ROWS rows
  // where it overlaps no other callout, else beside the callouts in a row; a dashed line to its bar
  // and down it, and a dot at its price. list: [{id, time,
  // price, num, text, color}]; sel: the selected id, drawn heavier. hitAt(x, y) -> id; centers:
  // each number's {id, x, y} in pane px.
  // Where a callout with a label `w` px wide sits, its bar at `x` on a pane `W` wide, among the
  // callouts already in `rows` (each row's [x0, x1] spans): at its bar in the first row it fits,
  // else beside a row's callouts, else at its bar in the first row. {pick: {cx, left, x0, x1}, row}
  function placeCallout(rows, x, w, W) {
    var R = CALLOUT_R;
    // the callout's extent with its number at cx: label to the right, or left near the edge
    var ext = function (cx) {
      var left = w && cx + R + 6 + w > W - LEVEL_TITLE_W;
      return {
        cx: cx,
        left: left,
        x0: left ? cx - R - 6 - w : cx - R,
        x1: left ? cx + R : cx + R + (w ? 6 + w : 0),
      };
    };
    var clashes = function (row, e) {
      return row.filter(function (b) {
        return e.x0 < b[1] + 6 && e.x1 > b[0] - 6;
      });
    };
    var pick = null,
      row = 0;
    rows.forEach(function (rw, i) {
      if (!pick && !clashes(rw, ext(x)).length) {
        pick = ext(x);
        row = i;
      }
    });
    rows.forEach(function (rw, i) {
      if (pick) return;
      var cl = clashes(rw, ext(x));
      var right = ext(
        Math.max.apply(
          null,
          cl.map(function (b) {
            return b[1];
          }),
        ) +
          6 +
          R,
      );
      var leftOf = ext(
        Math.min.apply(
          null,
          cl.map(function (b) {
            return b[0];
          }),
        ) -
          6 -
          R -
          (w ? 6 + w : 0),
      );
      [right, leftOf].forEach(function (e) {
        if (!pick && e.x0 >= 0 && e.x1 <= W && !clashes(rw, e).length) {
          pick = e;
          row = i;
        }
      });
    });
    return { pick: pick || ext(x), row: row };
  }
  function CalloutPrimitive(chartRef, P) {
    var self = this;
    this._series = null;
    this._req = null;
    this.list = [];
    this.sel = null;
    this.hits = [];
    this.centers = [];
    var renderer = {
      draw: function (target) {
        self.hits = [];
        self.centers = [];
        if (!self._series || !self.list.length) return;
        var ts = chartRef().timeScale();
        target.useMediaCoordinateSpace(function (s) {
          var c = s.context,
            W = s.mediaSize.width,
            H = s.mediaSize.height,
            rows = [],
            R = CALLOUT_R;
          for (var k = 0; k < CALLOUT_ROWS; k++) rows.push([]);
          c.font = "600 12px " + tok("--ed-sans");
          self.list.forEach(function (m) {
            var x = ts.timeToCoordinate(m.time),
              y = self._series.priceToCoordinate(m.price);
            if (x == null || y == null) return;
            var w = m.text ? c.measureText(m.text).width + 14 : 0;
            var placed = placeCallout(rows, x, w, W),
              pick = placed.pick,
              row = placed.row;
            rows[row].push([pick.x0, pick.x1]);
            var on = m.id === self.sel,
              cy = CALLOUT_TOP + row * CALLOUT_ROW,
              cx = pick.cx;
            var stripBottom = CALLOUT_TOP + (CALLOUT_ROWS - 1) * CALLOUT_ROW + R + 4;
            c.save();
            c.strokeStyle = alpha(m.color, on ? 0.95 : 0.6);
            c.lineWidth = on ? 2 : 1;
            c.setLineDash([4, 4]);
            c.beginPath();
            c.moveTo(cx, cy + R);
            c.lineTo(cx, stripBottom);
            c.lineTo(x, stripBottom + 8);
            c.lineTo(x, H);
            c.stroke();
            c.setLineDash([]);
            c.fillStyle = m.color;
            c.beginPath();
            c.arc(x, y, on ? 5 : 4, 0, 2 * Math.PI);
            c.fill();
            c.fillStyle = P.bg;
            c.lineWidth = on ? 3 : 2;
            c.strokeStyle = m.color;
            c.beginPath();
            c.arc(cx, cy, R, 0, 2 * Math.PI);
            c.fill();
            c.stroke();
            c.fillStyle = P.ink;
            c.textAlign = "center";
            c.textBaseline = "middle";
            c.fillText(String(m.num), cx, cy + 0.5);
            if (w) {
              var bx = pick.left ? cx - R - 6 - w : cx + R + 6,
                by = cy - 11;
              c.fillStyle = alpha(P.bg, 0.94);
              c.strokeStyle = alpha(m.color, on ? 1 : 0.8);
              c.lineWidth = on ? 2 : 1;
              c.fillRect(bx, by, w, 22);
              c.strokeRect(bx, by, w, 22);
              c.fillStyle = P.ink;
              c.textAlign = "left";
              c.fillText(m.text, bx + 7, cy + 0.5);
              self.hits.push({ id: m.id, x0: bx, x1: bx + w, y0: by, y1: by + 22 });
            }
            self.hits.push({ id: m.id, x0: cx - R, x1: cx + R, y0: cy - R, y1: cy + R });
            self.centers.push({ id: m.id, x: cx, y: cy });
            c.restore();
          });
        });
      },
    };
    primitive(self, renderer, "top");
    this.set = function (list, sel) {
      self.list = list;
      self.sel = sel;
      if (self._req) self._req();
    };
    this.hitAt = function (x, y) {
      var h = self.hits.filter(function (b) {
        return x >= b.x0 && x <= b.x1 && y >= b.y0 && y <= b.y1;
      })[0];
      return h ? h.id : null;
    };
  }
  // A time x price grid of served cells (the book heatmap): each cell {t: bucket index, price,
  // bid, ask, side} is drawn at its own bucket and price, coloured by its served side, brightness
  // its size against the served max_size. Nothing is summed, re-binned or interpolated.
  function HeatPrimitive(chartRef) {
    var self = this;
    this._series = null;
    this._req = null;
    this.h = null;
    this.step = 0.01;
    this.up = null; // the theme's, from set()
    this.down = null;
    var renderer = {
      draw: function (target) {
        var h = self.h;
        if (!self._series || !h || !h.cells.length) return;
        var ts = chartRef().timeScale();
        target.useBitmapCoordinateSpace(function (s) {
          var c = s.context,
            hr = s.horizontalPixelRatio,
            vr = s.verticalPixelRatio;
          var bw = Math.max(1, ts.options().barSpacing);
          h.cells.forEach(function (cell) {
            var x = ts.timeToCoordinate(h.bucket_ts[cell.bucket]);
            var y1 = self._series.priceToCoordinate(cell.level_price + self.step / 2),
              y2 = self._series.priceToCoordinate(cell.level_price - self.step / 2);
            if (x == null || y1 == null || y2 == null) return;
            // the served side: BID green, ASK red, EVEN (equal sizes) neutral
            var side = cell.dominant_side;
            var a = window.EdDraw.strength(
              side === "ASK" ? cell.ASKS_TOTAL_VOLUME : cell.BIDS_TOTAL_VOLUME,
              h.max_size,
            );
            if (a == null) return; // an unknown size, or a book with no size: nothing to draw
            c.fillStyle = side === "BID" ? self.up : side === "ASK" ? self.down : self.even;
            c.globalAlpha = a;
            c.fillRect(
              (x - bw / 2) * hr,
              Math.min(y1, y2) * vr,
              bw * hr,
              Math.max(1, Math.abs(y2 - y1)) * vr,
            );
          });
          c.globalAlpha = 1;
        });
      },
    };
    primitive(self, renderer, "bottom");
    this.autoscaleInfo = function () {
      var h = self.h;
      if (!h || h.display_lo == null) return null;
      return { priceRange: { minValue: h.display_lo, maxValue: h.display_hi } }; // the served default window
    };
    this.set = function (h, up, down, even) {
      self.h = h;
      self.up = up;
      self.down = down;
      self.even = even;
      // a cell's height: the smallest gap between two served prices (drawing only)
      var ps = h
        ? h.cells
            .map(function (c) {
              return c.level_price;
            })
            .sort(function (a, b) {
              return a - b;
            })
        : [];
      var gap = Infinity;
      for (var i = 1; i < ps.length; i++)
        if (ps[i] > ps[i - 1]) gap = Math.min(gap, ps[i] - ps[i - 1]);
      self.step = isFinite(gap) ? gap : 0.01;
      if (self._req) self._req();
    };
    // the served cell drawn under a time and price (hit-testing the drawing, in pixels): in that
    // time bucket, the nearest cell whose drawn row is within half its height, or HIT_PX, of it
    this.cellAt = function (time, price) {
      var h = self.h;
      if (!h || !self._series) return null;
      var t = Math.round((time - h.since_ts) / h.bucket_sec);
      var y = self._series.priceToCoordinate(price);
      var best = null,
        bestPx = Infinity;
      h.cells.forEach(function (c) {
        var cy = self._series.priceToCoordinate(c.level_price),
          y1 = self._series.priceToCoordinate(c.level_price + self.step / 2),
          y2 = self._series.priceToCoordinate(c.level_price - self.step / 2);
        if (c.bucket !== t || y == null || cy == null || y1 == null || y2 == null) return;
        var px = Math.abs(cy - y);
        if (px <= Math.max(Math.abs(y2 - y1) / 2, HIT_PX) && px < bestPx) {
          best = c;
          bestPx = px;
        }
      });
      return best;
    };
  }
  // User trend lines (and the one being placed). Points are {time, price}; x comes from the
  // chart's own time->logical mapping so a line survives a timeframe change.
  function DrawingPrimitive(ctx) {
    var self = this;
    this._series = null;
    this._req = null;
    this.lines = [];
    this.preview = null;
    this.color = null; // the theme's accent, set by the chart that makes it
    function xy(p) {
      var lg = ctx.logicalOf(p.time);
      var x = lg == null ? null : ctx.chart.timeScale().logicalToCoordinate(lg);
      var y = self._series ? self._series.priceToCoordinate(p.price) : null;
      return x == null || y == null ? null : [x, y];
    }
    var renderer = {
      draw: function (target) {
        var all = self.lines.slice();
        if (self.preview) all.push(self.preview);
        if (!all.length) return;
        target.useBitmapCoordinateSpace(function (s) {
          var c = s.context,
            hr = s.horizontalPixelRatio,
            vr = s.verticalPixelRatio;
          all.forEach(function (ln) {
            var a = xy(ln.a),
              b = xy(ln.b);
            if (!a || !b) return;
            c.strokeStyle = ln === self.preview ? alpha(self.color, 0.6) : self.color;
            c.lineWidth = Math.max(1, Math.round(1.5 * hr));
            c.beginPath();
            c.moveTo(a[0] * hr, a[1] * vr);
            c.lineTo(b[0] * hr, b[1] * vr);
            c.stroke();
            [a, b].forEach(function (p) {
              c.fillStyle = self.color;
              c.beginPath();
              c.arc(p[0] * hr, p[1] * vr, 2.5 * hr, 0, 2 * Math.PI);
              c.fill();
            });
          });
        });
      },
    };
    primitive(self, renderer, "top");
    this.redraw = function () {
      if (self._req) self._req();
    };
  }

  function create(host, opts) {
    var P = palette();
    host.classList.add("tvc");
    host.innerHTML =
      '<div class="tvc-plot"></div>' +
      '<div class="tvc-legend"></div>' +
      '<div class="tvc-pin" hidden></div>' +
      '<div class="tvc-edge tvc-edge-top"></div><div class="tvc-edge tvc-edge-bot"></div>' +
      '<div class="tvc-ctl">' +
      '<button type="button" class="tvc-btn tvc-latest" title="Scroll to the latest bar" hidden>&#187;</button>' +
      '<button type="button" class="tvc-btn tvc-auto on" title="Auto-fit price (A)">A</button>' +
      '<button type="button" class="tvc-btn tvc-log" title="Logarithmic price scale (L)">L</button>' +
      "</div>";
    var plot = host.querySelector(".tvc-plot"),
      legend = host.querySelector(".tvc-legend"),
      pinBox = host.querySelector(".tvc-pin"),
      btnLatest = host.querySelector(".tvc-latest"),
      btnAuto = host.querySelector(".tvc-auto"),
      btnLog = host.querySelector(".tvc-log");
    // each time the chart holds, a bar's or a heatmap bucket's, and its served labels: the axis
    // marks by kind (`ticks`: year, month, day, time) and the crosshair's time (`full`)
    var barLabels = [],
      heatLabels = [],
      formingLabels = [],
      labels = new Map();
    function served(t) {
      return labels.get(t);
    }
    // a bar's served time labels: its axis ticks and its crosshair time
    function labelOf(b) {
      return [Number(b.t), { ticks: b.ticks, full: b.time_ct }];
    }
    function heldLabels(bars, heat, forming) {
      barLabels = bars;
      heatLabels = heat;
      formingLabels = forming;
      labels = new Map(barLabels.concat(formingLabels, heatLabels));
    }
    // the time axis's mark at `t` (its kind: 0 year, 1 month, 2 day, 3 time, 4 with seconds,
    // which the axis does not show), and the crosshair's time: as served, "-" where none was
    function tickLabel(t, type) {
      var l = served(t);
      return l && l.ticks ? l.ticks[type > 3 ? 3 : type] : "-";
    }
    function crossLabel(t) {
      var l = served(t);
      return l && l.full != null ? l.full : "-";
    }

    var chart = LWC.createChart(plot, {
      autoSize: true,
      layout: {
        background: { type: "solid", color: P.bg },
        textColor: P.text,
        fontSize: 11,
        fontFamily: tok("--ed-sans"),
        attributionLogo: true,
      },
      grid: { vertLines: { color: P.grid }, horzLines: { color: P.grid } },
      crosshair: { mode: LWC.CrosshairMode.Normal },
      rightPriceScale: {
        autoScale: true,
        borderColor: P.edge,
        scaleMargins: { top: 0.08, bottom: 0.22 },
      },
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 8,
        borderColor: P.edge,
        tickMarkFormatter: tickLabel,
      },
      localization: { timeFormatter: crossLabel },
      handleScroll: {
        mouseWheel: true,
        pressedMouseMove: true,
        horzTouchDrag: true,
        vertTouchDrag: true,
      },
      handleScale: {
        axisPressedMouseMove: { time: true, price: true },
        axisDoubleClickReset: { time: true, price: true },
        mouseWheel: true,
        pinch: true,
      },
      kineticScroll: { mouse: false, touch: true },
    });
    var candles = chart.addSeries(LWC.CandlestickSeries, {
      upColor: P.up,
      downColor: P.down,
      wickUpColor: P.up,
      wickDownColor: P.down,
      borderVisible: false,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    // the price under the operator's click: a place on this chart's own scale, not a served value,
    // as the scale's own labels write it (the library's formatter); none where the scale has no
    // price (the library's coordinateToPrice gives null there)
    function cursorPrice(p) {
      return orDash(p == null ? null : candles.priceFormatter().format(p));
    }
    // the live Schwab LAST_PRICE (the header's value), drawn as its own line; the candles are
    // Schwab's completed bars, and the bars forming from its trades over them (api.forming)
    var liveLine = null;
    // line mode: the closes as one line; the candles stay (transparent) so price lines keep their series
    var closeLine = chart.addSeries(LWC.LineSeries, {
      color: P.accent,
      lineWidth: 2,
      visible: false,
      lastValueVisible: false,
      priceLineVisible: false,
    });
    var volume = chart.addSeries(LWC.HistogramSeries, {
      priceScaleId: "vol",
      priceFormat: { type: "volume" },
      lastValueVisible: false,
      priceLineVisible: false,
    });
    chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    var vwapLine = chart.addSeries(LWC.LineSeries, {
      color: P.accent,
      lineWidth: 2,
      lastValueVisible: true,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
      title: "VWAP",
    });
    var band = new BandPrimitive();
    candles.attachPrimitive(band);
    var callouts = new CalloutPrimitive(function () {
      return chart;
    }, P);
    candles.attachPrimitive(callouts);
    var profile = new ProfilePrimitive("right", 0.32, true, "normal");
    candles.attachPrimitive(profile);
    // the session volume profile on the left edge, as the reference draws it (the candles set
    // the price range; the profile does not widen it)
    var vprofile = new ProfilePrimitive("left", PROFILE_FRAC, false, "bottom");
    candles.attachPrimitive(vprofile); // behind the candles
    var zones = new ZonesPrimitive();
    candles.attachPrimitive(zones);
    // the heatmap's buckets on the time axis (no values: whitespace points), carrying its cells
    var timeline = chart.addSeries(LWC.LineSeries, {
      color: "rgba(0,0,0,0)",
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
      lineVisible: false,
      pointMarkersVisible: false,
    });
    var heat = new HeatPrimitive(function () {
      return chart;
    });
    timeline.attachPrimitive(heat);

    var S = {
      bars: [],
      tf: "5",
      symbol: "",
      levels: [],
      priceLines: [],
      unlabelled: [],
      nearestN: opts.nearestN,
      pinned: null,
      tool: "cursor",
      style: "candles",
      hlines: [],
      drawKey: null,
      markerMeta: {},
      onMarkerClick: null,
      markerList: [],
      markersShown: [],
      markerSel: null,
      lastBarLabel: null,
      served: null, // the bars panel's bars drawn
      forming: { bars: [], time: null }, // the forming panel's bars drawn over them
    };
    // a served bar as the chart holds it, and its points on the candle and line series
    function barOf(b) {
      return {
        t: Number(b.t),
        OPEN_PRICE: b.OPEN_PRICE,
        HIGH_PRICE: b.HIGH_PRICE,
        LOW_PRICE: b.LOW_PRICE,
        CLOSE_PRICE: b.CLOSE_PRICE,
        VOLUME: b.VOLUME,
        chg: b.chg,
        chg_text: b.chg_text,
        time_ct: b.time_ct,
        VOLUME_text: b.VOLUME_text,
        OPEN_PRICE_text: b.OPEN_PRICE_text,
        HIGH_PRICE_text: b.HIGH_PRICE_text,
        LOW_PRICE_text: b.LOW_PRICE_text,
        CLOSE_PRICE_text: b.CLOSE_PRICE_text,
      };
    }
    function candleOf(b) {
      return {
        time: b.t,
        open: b.OPEN_PRICE,
        high: b.HIGH_PRICE,
        low: b.LOW_PRICE,
        close: b.CLOSE_PRICE,
      };
    }
    function closeOf(b) {
      return { time: b.t, value: b.CLOSE_PRICE };
    }

    // ---- time <-> logical (bars are sorted, time = bar start in epoch seconds) ----
    function barIndexAt(t) {
      var b = S.bars,
        lo = 0,
        hi = b.length - 1,
        ans = -1;
      while (lo <= hi) {
        var mid = (lo + hi) >> 1;
        if (b[mid].t <= t) {
          ans = mid;
          lo = mid + 1;
        } else hi = mid - 1;
      }
      return ans;
    }
    function logicalOf(t) {
      var b = S.bars;
      if (!b.length) return null;
      var i = barIndexAt(t),
        step = TF_SECONDS[S.tf]; // S.tf is always one of TFS (setBars), each with its seconds
      if (i < 0) return (t - b[0].t) / step;
      var next = i + 1 < b.length ? b[i + 1].t : b[i].t + step;
      return i + Math.min(1, (t - b[i].t) / Math.max(1, next - b[i].t));
    }
    var draw = new DrawingPrimitive({ chart: chart, logicalOf: logicalOf });
    draw.color = P.accent2;
    candles.attachPrimitive(draw);

    // ---- the wheel over the price axis rescales price about the middle of the visible range, as
    // TradingView does (the library's wheel zooms time only); auto-fit turns off ----
    (function installPriceAxisWheel() {
      plot.addEventListener(
        "wheel",
        function (e) {
          if (e.clientX - plot.getBoundingClientRect().left <= chart.timeScale().width()) return; // the plot: time
          e.preventDefault();
          e.stopPropagation();
          var ps = chart.priceScale("right"),
            r = ps.getVisibleRange();
          if (!r) return;
          var log = ps.options().mode === LWC.PriceScaleMode.Logarithmic && r.from > 0;
          var lo = log ? Math.log(r.from) : r.from,
            hi = log ? Math.log(r.to) : r.to;
          var mid = (lo + hi) / 2,
            half = ((hi - lo) / 2) * Math.exp(e.deltaY * 0.002); // down: wider range
          setAuto(false);
          ps.setVisibleRange(
            log
              ? { from: Math.exp(mid - half), to: Math.exp(mid + half) }
              : { from: mid - half, to: mid + half },
          );
          scheduleLevels();
        },
        { passive: false, capture: true },
      );
    })();

    // ---- vertical plot drag must pan price even in auto-fit ----
    (function installVerticalPan() {
      var start = null;
      plot.addEventListener(
        "pointerdown",
        function (e) {
          start = { x: e.clientX, y: e.clientY };
        },
        true,
      );
      document.addEventListener(
        "pointermove",
        function (e) {
          if (!start || !(e.buttons & 1) || S.tool !== "cursor") return;
          var dx = Math.abs(e.clientX - start.x),
            dy = Math.abs(e.clientY - start.y);
          if (dy > 4 && dy > dx && chart.priceScale("right").options().autoScale) setAuto(false);
        },
        true,
      );
      document.addEventListener(
        "pointerup",
        function () {
          start = null;
          scheduleLevels();
          syncButtons();
        },
        true,
      );
    })();

    function setAuto(on) {
      chart.priceScale("right").applyOptions({ autoScale: !!on });
      syncButtons();
      scheduleLevels();
    }
    function syncButtons() {
      btnAuto.classList.toggle("on", !!chart.priceScale("right").options().autoScale);
      btnLog.classList.toggle(
        "on",
        chart.priceScale("right").options().mode === LWC.PriceScaleMode.Logarithmic,
      );
      var pos = chart.timeScale().scrollPosition();
      btnLatest.hidden = !(S.bars.length && pos < -2);
    }
    btnAuto.addEventListener("click", function () {
      setAuto(!chart.priceScale("right").options().autoScale);
    });
    btnLog.addEventListener("click", function () {
      var log = chart.priceScale("right").options().mode === LWC.PriceScaleMode.Logarithmic;
      chart
        .priceScale("right")
        .applyOptions({ mode: log ? LWC.PriceScaleMode.Normal : LWC.PriceScaleMode.Logarithmic });
      syncButtons();
      scheduleLevels();
    });
    btnLatest.addEventListener("click", function () {
      chart.timeScale().scrollToRealTime();
    });

    // the default view: from the first bar at or after S.viewFrom (a served time, e.g. the
    // session's open) to the latest; with no bar there yet, the newest 140 (60 daily)
    function showRecent() {
      var n = S.bars.length;
      if (!n) return;
      var from = n - (S.tf === "D" ? 60 : 140);
      if (S.viewFrom != null) {
        var i = barIndexAt(S.viewFrom);
        if (i < 0 || S.bars[i].t < S.viewFrom) i += 1;
        if (i < n) from = i;
      }
      chart.timeScale().setVisibleLogicalRange({ from: Math.max(-2, from - 1), to: n + 8 });
    }
    function resetAll() {
      chart.priceScale("right").applyOptions({ autoScale: true, mode: LWC.PriceScaleMode.Normal });
      chart.timeScale().resetTimeScale();
      showRecent();
      syncButtons();
      scheduleLevels();
    }

    // ---- legend + click-to-pin readout (no hover box, by the operator's standard) ----
    function barAt(t) {
      var i = barIndexAt(t);
      return i >= 0 && S.bars[i].t === t ? S.bars[i] : null;
    }
    function ohlcHtml(b) {
      if (!b) return "";
      var cls = window.EdDraw.bySign(b.chg, "up", "dn", ""); // the served bar change
      return (
        '<span>O <b class="' +
        cls +
        '">' +
        b.OPEN_PRICE_text +
        '</b></span><span>H <b class="' +
        cls +
        '">' +
        b.HIGH_PRICE_text +
        '</b></span><span>L <b class="' +
        cls +
        '">' +
        b.LOW_PRICE_text +
        '</b></span><span>C <b class="' +
        cls +
        '">' +
        b.CLOSE_PRICE_text +
        "</b></span><span>Vol <b>" +
        esc(orDash(b.VOLUME_text)) +
        "</b></span>"
      );
    }
    function paintLegend() {
      var b = S.pinned ? barAt(S.pinned.time) : S.bars[S.bars.length - 1];
      var tfLbl = S.tf === "D" ? "1D" : S.tf === "60" ? "1h" : S.tf + "m";
      legend.innerHTML =
        '<span class="tvc-sym">' +
        esc(S.symbol) +
        '</span><span class="tvc-tf">' +
        tfLbl +
        "</span>" +
        ohlcHtml(b) +
        (S.lastBarLabel ? "<span>Last completed bar " + esc(S.lastBarLabel) + "</span>" : "") +
        (S.forming.time ? "<span>Forming · last trade " + esc(S.forming.time) + "</span>" : "");
    }
    function paintPin() {
      if (!S.pinned) {
        pinBox.hidden = true;
        return;
      }
      var b = barAt(S.pinned.time);
      var cell = !b && heat.h ? heat.cellAt(S.pinned.time, S.pinned.price) : null;
      if (!b && heat.h) {
        // the heatmap's readout: the served cell under the pin, its own price, bid and ask (the
        // price its sizes rest at, never the click's place between two levels)
        pinBox.hidden = false;
        pinBox.innerHTML =
          '<div class="tvc-pin-h"><span>' +
          esc(cell ? heat.h.bucket_ct[cell.bucket] : "-") + // the served bucket's time
          "</span>" +
          '<button type="button" class="tvc-pin-x" title="Close (Esc)">&#215;</button></div>' +
          '<div class="tvc-pin-g"><span>Price</span><b>' +
          esc(orDash(cell ? cell.level_price_text : null)) +
          "</b><span>Bid size</span><b>" +
          esc(orDash(cell ? cell.BIDS_TOTAL_VOLUME_text : null)) +
          "</b><span>Ask size</span><b>" +
          esc(orDash(cell ? cell.ASKS_TOTAL_VOLUME_text : null)) +
          "</b></div>";
        pinBox.querySelector(".tvc-pin-x").addEventListener("click", function () {
          unpin();
        });
        return;
      }
      if (!b) {
        S.pinned = null;
        pinBox.hidden = true;
        return;
      }
      pinBox.hidden = false;
      var chg = b.chg; // served per bar: its colour
      pinBox.innerHTML =
        '<div class="tvc-pin-h"><span>' +
        esc(b.time_ct) + // served per bar
        "</span>" +
        '<button type="button" class="tvc-pin-x" title="Close (Esc)">&#215;</button></div>' +
        '<div class="tvc-pin-g"><span>Open</span><b>' +
        b.OPEN_PRICE_text +
        "</b><span>High</span><b>" +
        b.HIGH_PRICE_text +
        "</b><span>Low</span><b>" +
        b.LOW_PRICE_text +
        "</b><span>Close</span><b>" +
        b.CLOSE_PRICE_text +
        '</b><span>Bar change</span><b class="' +
        window.EdDraw.bySign(chg, "up", "dn", "") +
        '">' +
        esc(orDash(b.chg_text)) + // served: "+1.25 (+0.18%)"
        "</b><span>Volume</span><b>" +
        esc(orDash(b.VOLUME_text)) +
        "</b>" +
        (S.pinned.price != null
          ? "<span>Price at click</span><b>" + cursorPrice(S.pinned.price) + "</b>"
          : "") +
        "</div>";
      pinBox.querySelector(".tvc-pin-x").addEventListener("click", function () {
        unpin();
      });
    }
    function unpin() {
      S.pinned = null;
      paintPin();
      paintLegend();
    }

    // ---- drawing tools ----
    function saveDrawings() {
      if (!S.drawKey) return;
      setPref(
        S.drawKey,
        JSON.stringify({
          trend: draw.lines.map(function (l) {
            return { a: l.a, b: l.b };
          }),
          hline: S.hlines.map(function (h) {
            return h.price;
          }),
        }),
      );
    }
    function clearDrawingObjects() {
      S.hlines.forEach(function (h) {
        candles.removePriceLine(h.line);
      });
      S.hlines = [];
      draw.lines = [];
      draw.preview = null;
      draw.redraw();
    }
    function addHline(price, save) {
      var line = candles.createPriceLine({
        price: price,
        color: P.accent2,
        lineWidth: 1,
        lineStyle: 0,
        axisLabelVisible: true,
        title: "",
      });
      S.hlines.push({ price: price, line: line, kind: "hline" });
      if (save) {
        S.undo.push("hline");
        saveDrawings();
      }
    }
    function loadDrawings() {
      clearDrawingObjects();
      S.undo = [];
      var raw = S.drawKey ? pref(S.drawKey, null) : null,
        d;
      try {
        d = raw ? JSON.parse(raw) : null;
      } catch {
        d = null;
      }
      if (!d) return;
      d.hline.forEach(function (p) {
        addHline(Number(p), false);
      });
      draw.lines = d.trend.filter(function (l) {
        return l && l.a && l.b;
      });
      draw.redraw();
    }
    S.undo = [];
    function undo() {
      var k = S.undo.pop();
      if (k === "hline" && S.hlines.length) {
        candles.removePriceLine(S.hlines.pop().line);
      } else if (k === "trend" && draw.lines.length) {
        draw.lines.pop();
        draw.redraw();
      }
      saveDrawings();
    }
    function setTool(t) {
      S.tool = t;
      draw.preview = null;
      draw.redraw();
      host.classList.toggle("tvc-drawing", t !== "cursor");
      chart.applyOptions({ handleScroll: { pressedMouseMove: t === "cursor" } });
      toolListeners.forEach(function (fn) {
        fn(t);
      });
    }
    var toolListeners = []; // the toolbar's tool buttons follow the tool, keyboard included

    // Drawing tools read the pointer directly. The library reports no click for a second click
    // at a different spot inside its double-click window (measured: two quick trend-line clicks
    // left the line unfinished), which TradingView never drops.
    function timeAtX(x) {
      var lg = chart.timeScale().coordinateToLogical(x);
      if (lg == null || !S.bars.length) return null;
      var i = Math.max(0, Math.min(S.bars.length - 1, Math.floor(lg))),
        step = TF_SECONDS[S.tf];
      return S.bars[i].t + (lg - i) * step;
    }
    (function installDrawPointer() {
      var down = null;
      plot.addEventListener(
        "pointerdown",
        function (e) {
          if (S.tool !== "cursor") down = { x: e.clientX, y: e.clientY };
        },
        true,
      );
      plot.addEventListener(
        "pointerup",
        function (e) {
          if (S.tool === "cursor" || !down) return;
          var moved = Math.abs(e.clientX - down.x) + Math.abs(e.clientY - down.y);
          down = null;
          if (moved > 6) return;
          var r = plot.getBoundingClientRect(),
            x = e.clientX - r.left,
            y = e.clientY - r.top;
          if (x > chart.timeScale().width()) return; // on the price axis
          var price = candles.coordinateToPrice(y),
            time = timeAtX(x);
          if (price == null || time == null) return;
          // this click is not a pin: the chart's own click of it, within 400 ms, is passed over
          S.justDrew = true;
          setTimeout(function () {
            S.justDrew = false;
          }, 400);
          if (S.tool === "hline") {
            addHline(price, true);
            setTool("cursor");
            return;
          }
          var pt = { time: time, price: price };
          if (!draw.preview) {
            draw.preview = { a: pt, b: pt };
            draw.redraw();
            return;
          }
          draw.lines.push({ a: draw.preview.a, b: pt });
          draw.preview = null;
          draw.redraw();
          S.undo.push("trend");
          saveDrawings();
          setTool("cursor");
        },
        true,
      );
    })();
    // A click pins the readout, read from the pointer as the drawing tools are: the library's own
    // click is not reported for a second click at another spot inside its double-click window
    (function installPinPointer() {
      var down = null;
      plot.addEventListener(
        "pointerdown",
        function (e) {
          var onPlot = e.button === 0 && e.target.tagName === "CANVAS";
          down = onPlot ? { x: e.clientX, y: e.clientY } : null;
        },
        true,
      );
      plot.addEventListener(
        "pointerup",
        function (e) {
          if (!down) return;
          var moved = Math.abs(e.clientX - down.x) + Math.abs(e.clientY - down.y);
          down = null;
          if (moved > 6) return; // a drag pans the chart
          var r = plot.getBoundingClientRect(),
            point = { x: e.clientX - r.left, y: e.clientY - r.top };
          if (point.x > chart.timeScale().width()) return; // on the price axis
          pinAt({ point: point, time: chart.timeScale().coordinateToTime(point.x) });
        },
        true,
      );
    })();
    function pinAt(p) {
      if (S.tool !== "cursor" || S.justDrew) return;
      // a click on a profile row selects it (the row's own gesture, e.g. a strike for every panel)
      var row = opts.onProfileClick
        ? profile.rowAt(p.point.x, p.point.y, chart.timeScale().width())
        : null;
      if (row) {
        opts.onProfileClick(row);
        return;
      }
      var hit = callouts.hitAt(p.point.x, p.point.y);
      if (hit != null && S.onMarkerClick) {
        S.onMarkerClick(S.markerMeta[hit]);
        return;
      }
      if (p.time == null) return;
      var price = (heat.h ? timeline : candles).coordinateToPrice(p.point.y); // the series carrying the price axis
      S.pinned = { time: p.time, price: price };
      paintPin();
      paintLegend();
    }
    chart.subscribeCrosshairMove(function (p) {
      if (S.tool === "trend" && draw.preview && p.point) {
        var price = candles.coordinateToPrice(p.point.y),
          time = timeAtX(p.point.x);
        if (price != null && time != null) {
          draw.preview = { a: draw.preview.a, b: { time: time, price: price } };
          draw.redraw();
        }
      }
    });

    // ---- key levels: only the nearest few INSIDE the visible price range ----
    var _lvlRaf = 0,
      _lastRange = "";
    function scheduleLevels() {
      if (!_lvlRaf)
        _lvlRaf = requestAnimationFrame(function () {
          _lvlRaf = 0;
          paintLevels(false);
        });
    }
    function paintLevels(force) {
      var h = plot.clientHeight,
        top = candles.coordinateToPrice(0),
        bot = candles.coordinateToPrice(Math.max(1, h - 30));
      var ref = S.bars.length ? S.bars[S.bars.length - 1].CLOSE_PRICE : null;
      var key = [top, bot, ref, S.levels.length, S.nearestN].join("|");
      if (!force && key === _lastRange) return;
      _lastRange = key;
      S.priceLines.concat(S.unlabelled).forEach(function (l) {
        candles.removePriceLine(l);
      });
      S.priceLines = [];
      S.unlabelled = [];
      if (top == null || bot == null || ref == null) return;
      var lo = Math.min(top, bot),
        hi = Math.max(top, bot);
      // the levels arrive nearest-first (served); keep the first N inside the visible range
      var pick = S.levels
        .filter(function (l) {
          return l.price >= lo && l.price <= hi;
        })
        .slice(0, S.nearestN);
      // levels beyond the visible range, pinned at the edge (served order: nearest first)
      function edge(sel, list, arrow) {
        host.querySelector(sel).innerHTML = list
          .slice(0, 2)
          .map(function (l) {
            return (
              '<span style="color:' +
              l.color +
              '">' +
              arrow +
              " " +
              esc(l.label) +
              " " +
              l.price_text +
              "</span>"
            );
          })
          .join("");
      }
      edge(
        ".tvc-edge-top",
        S.levels.filter(function (l) {
          return l.price > hi;
        }),
        "&#9650;",
      );
      edge(
        ".tvc-edge-bot",
        S.levels.filter(function (l) {
          return l.price < lo;
        }),
        "&#9660;",
      );
      // one label per LEVEL_LABEL_GAP of height: a level whose label would overlap a nearer
      // level's keeps its line, and the nearer label counts it (+N; all are in the levels list)
      var labelled = [];
      pick.forEach(function (l) {
        var y = candles.priceToCoordinate(l.price);
        var near =
          y == null
            ? null
            : labelled.filter(function (x) {
                return Math.abs(x.y - y) < LEVEL_LABEL_GAP;
              })[0];
        if (near) {
          near.n += 1;
          near.line.applyOptions({ title: near.first + " +" + (near.n - 1) });
          if (Math.abs(near.y - y) >= 0.5)
            S.unlabelled.push(
              candles.createPriceLine({
                price: l.price,
                color: l.color,
                lineWidth: l.width,
                lineStyle: l.style,
                axisLabelVisible: false,
                title: "",
              }),
            );
          return;
        }
        var line = candles.createPriceLine({
          price: l.price,
          color: l.color,
          lineWidth: l.width,
          lineStyle: l.style,
          axisLabelVisible: true,
          title: l.label,
        });
        labelled.push({ line: line, first: l.label, n: 1, y: y });
        S.priceLines.push(line);
      });
    }
    chart.timeScale().subscribeVisibleLogicalRangeChange(function () {
      scheduleLevels();
      syncButtons();
    });
    plot.addEventListener("wheel", scheduleLevels, { passive: true });
    new ResizeObserver(scheduleLevels).observe(plot);

    // ---- keyboard (TradingView shortcuts), only while this chart is on screen ----
    document.addEventListener("keydown", function (e) {
      if (!host.offsetParent) return;
      if (/INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
      if (e.altKey && (e.key === "r" || e.key === "R")) {
        e.preventDefault();
        resetAll();
      } else if (e.key === "Escape") {
        if (S.tool !== "cursor") setTool("cursor");
        else unpin();
      } else if (e.altKey && (e.key === "h" || e.key === "H")) {
        e.preventDefault();
        setTool("hline");
      } else if (e.altKey && (e.key === "t" || e.key === "T")) {
        e.preventDefault();
        setTool("trend");
      } else if ((e.ctrlKey || e.metaKey) && (e.key === "z" || e.key === "Z")) {
        e.preventDefault();
        undo();
      }
    });

    function applyTheme() {
      P = palette();
      chart.applyOptions({
        layout: { background: { type: "solid", color: P.bg }, textColor: P.text },
        grid: { vertLines: { color: P.grid }, horzLines: { color: P.grid } },
        rightPriceScale: { borderColor: P.edge },
        timeScale: { borderColor: P.edge },
      });
      paintStyle();
      vwapLine.applyOptions({ color: P.accent });
      draw.color = P.accent2;
      draw.redraw();
      api.setVolume(S.bars);
      paintLevels(true);
    }
    document.addEventListener("ed:theme", applyTheme);
    function paintStyle() {
      var line = S.style === "line",
        none = "rgba(0,0,0,0)";
      candles.applyOptions({
        upColor: line ? none : P.up,
        downColor: line ? none : P.down,
        wickUpColor: line ? none : P.up,
        wickDownColor: line ? none : P.down,
      });
      closeLine.applyOptions({ visible: line, color: P.accent });
    }

    var api = {
      chart: chart,
      candles: candles,
      palette: function () {
        return P;
      },
      // Replace the whole series (ticker or timeframe change). `forming`: the bars Schwab has not
      // sent whole, carried in the same answer (push.bars.bars), drawn over the new bars in this
      // one call, so no frame shows new bars without the newest bar as it stands. A page that
      // draws again with the bars it last passed (the same served array) keeps the forming bars
      // drawn over them since.
      setBars: function (bars, tf, symbol, lastBarLabel, forming) {
        var changed = tf !== S.tf || symbol !== S.symbol;
        S.lastBarLabel = lastBarLabel;
        if (changed || bars !== S.served) {
          S.served = bars;
          S.forming = { bars: [], time: null };
          S.bars = bars.map(barOf);
          heldLabels(bars.map(labelOf), heatLabels, []); // new bars drop the forming ones
          S.tf = tf;
          S.symbol = symbol;
          candles.setData(S.bars.map(candleOf));
          closeLine.setData(S.bars.map(closeOf));
          api.setVolume(S.bars);
          if (forming) api.forming(forming); // the newest bar as it stands with them
        }
        if (changed) {
          api.setLivePrice(null);
          S.pinned = null;
          paintPin();
          var dk = "ed.tvc.draw." + symbol;
          if (dk !== S.drawKey) {
            S.drawKey = dk;
            loadDrawings();
          }
          chart.priceScale("right").applyOptions({ autoScale: true });
          showRecent();
        }
        // the pin first (a pin whose bar the new bars do not hold goes), then the legend it reads
        paintPin();
        paintLegend();
        draw.redraw();
        syncButtons();
        paintLevels(true);
      },
      // The `forming` panel (push.bars.forming) at the chart's timeframe, or the bars carried in a
      // `bars` answer: the bars Schwab has not sent whole, each drawn over the newest bar of its
      // time or after it, as served
      forming: function (d) {
        if (d.tf !== S.tf) return;
        S.forming = { bars: d.bars.map(barOf), time: d.TRADE_TIME_MILLIS_text };
        heldLabels(barLabels, heatLabels, d.bars.map(labelOf)); // each forming bar's served time
        S.forming.bars.forEach(function (b) {
          var last = S.bars[S.bars.length - 1];
          if (last && b.t < last.t) return; // older than a bar drawn since: the chart's own
          candles.update(candleOf(b));
          closeLine.update(closeOf(b));
          volume.update(api._volPoint(b));
          if (last && b.t === last.t) S.bars[S.bars.length - 1] = b;
          else S.bars.push(b);
        });
        paintLegend();
      },
      _volPoint: function (b) {
        return b.VOLUME == null
          ? { time: b.t }
          : {
              time: b.t,
              value: b.VOLUME,
              color: alpha(window.EdDraw.bySign(b.chg, P.up, P.down, P.ink3), 0.7),
            };
      },
      setVolume: function (bars) {
        volume.setData(bars.map(api._volPoint));
      },
      // VWAP, one point per bar, served for the chart's timeframe (the levels panel's tf: the
      // value as of the bar's last minute, stamped with the bar's t). Rows are [t, vwap].
      setVwap: function (rows) {
        vwapLine.setData(
          rows
            .filter(function (r) {
              return r && r[1] != null;
            })
            .map(function (r) {
              return { time: r[0], value: r[1] };
            }),
        );
      },
      setStyle: function (style) {
        S.style = style === "line" ? "line" : "candles";
        paintStyle();
      },
      setValueArea: function (val, vah) {
        band.set(val, vah, alpha(P.warn, 0.1));
      },
      // levels: [{id, price, label, color, style, width}]
      setLevels: function (levels) {
        S.levels = levels.filter(function (l) {
          return l && isFinite(l.price);
        });
        paintLevels(true);
      },
      setNearestN: function (n) {
        S.nearestN = n;
        paintLevels(true);
      },
      // markers: [{id, time, price, num, text, color, meta}], drawn as numbered callouts at their
      // bar and price; one before the first bar has no bar and is not drawn (the desk panel counts
      // those, markers_off_chart); the selected one (selectMarker) is drawn heavier; a click on
      // one calls onClick(meta)
      setMarkers: function (list, onClick) {
        S.markerList = list;
        S.onMarkerClick = onClick;
        api.selectMarker(S.markerSel);
      },
      selectMarker: function (id) {
        S.markerSel = id;
        S.markerMeta = {};
        var m = [];
        S.markerList.forEach(function (x) {
          var i = barIndexAt(Number(x.time));
          if (i < 0) return;
          S.markerMeta[x.id] = x.meta;
          m.push({
            id: x.id,
            time: S.bars[i].t,
            price: x.price,
            num: x.num,
            text: x.text,
            color: x.color,
          });
        });
        m.sort(function (a, b) {
          return a.time - b.time;
        });
        callouts.set(m, id);
        S.markersShown = m.map(function (x) {
          return x.id;
        });
        var strip = CALLOUT_TOP + (CALLOUT_ROWS - 1) * CALLOUT_ROW + CALLOUT_R + 10; // px the callouts take
        chart.priceScale("right").applyOptions({
          scaleMargins: {
            top: m.length ? Math.min(0.4, strip / Math.max(1, plot.clientHeight)) : 0.08,
            bottom: 0.22,
          },
        });
        scheduleLevels();
      },
      scrollToTime: function (t) {
        var lg = logicalOf(Number(t));
        if (lg == null) return;
        var r = chart.timeScale().getVisibleLogicalRange();
        var w = r ? r.to - r.from : 120;
        var to = Math.min(lg + w / 2, S.bars.length + 8); // never scroll past the latest bar
        chart.timeScale().setVisibleLogicalRange({ from: to - w, to: to });
      },
      setTool: setTool,
      undo: undo,
      onTool: function (fn) {
        toolListeners.push(fn);
        fn(S.tool);
      },
      clearDrawings: function () {
        clearDrawingObjects();
        S.undo = [];
        saveDrawings();
      },
      resetAll: resetAll,
      screenshot: function () {
        var c = chart.takeScreenshot(),
          a = document.createElement("a");
        a.href = c.toDataURL("image/png");
        a.download = S.symbol + "_" + (S.tf === "D" ? "1D" : S.tf + "m") + ".png"; // as drawn
        a.click();
      },
      fullscreen: function () {
        var el = opts.fullscreenEl || host;
        if (document.fullscreenElement) document.exitFullscreen();
        else if (el.requestFullscreen) el.requestFullscreen();
      },
      // The live price row's LAST_PRICE. A null price removes the line. `said`: the price's one
      // verdict (EdShell.livePriceSaid): its words are the title, and while the price is not live
      // the line takes the not-live colour, as every other surface of the price is dimmed.
      setLivePrice: function (price, said) {
        if (price == null) {
          if (liveLine) {
            candles.removePriceLine(liveLine);
            liveLine = null;
          }
          return;
        }
        var opts = {
          price: price,
          color: said.stale ? P.stale : P.accent,
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: true,
          title: said.words ? "LAST · " + said.words : "LAST",
        };
        if (liveLine) liveLine.applyOptions(opts);
        else liveLine = candles.createPriceLine(opts);
      },
      state: function () {
        var r = chart.timeScale().getVisibleLogicalRange();
        return {
          bars: S.bars.length,
          // the newest candle the candle series draws, as the library holds it
          lastCandle: (function (d) {
            return d.length ? d[d.length - 1] : null;
          })(candles.data()),
          // the newest volume bar drawn (a candle with no volume has none)
          lastVolume: (function (d) {
            return d.length ? d[d.length - 1] : null;
          })(volume.data()),
          tf: S.tf,
          symbol: S.symbol,
          from: r && r.from,
          to: r && r.to,
          livePrice: liveLine ? liveLine.options().price : null,
          liveTitle: liveLine ? liveLine.options().title : null,
          liveColor: liveLine ? liveLine.options().color : null,
          autoScale: chart.priceScale("right").options().autoScale,
          levelsShown: S.priceLines.length,
          pinned: S.pinned,
          tool: S.tool,
          drawings: draw.lines.length + S.hlines.length,
          profile: { rows: profile.rows.length, style: profile.style, selected: profile.sel },
          heatCells: heat.h ? heat.h.cells.length : 0,
          // the first time the chart holds, as its axis marks it by day and its crosshair reads it
          firstTime: (function (t) {
            return t == null ? null : { day: tickLabel(t, 2), crosshair: crossLabel(t) };
          })(S.bars.length ? S.bars[0].t : heat.h ? heat.h.bucket_ts[0] : null),
          // the newest bar's, a forming one's too, as its axis and its crosshair read it
          lastTime: (function (t) {
            return t == null ? null : { time: tickLabel(t, 3), crosshair: crossLabel(t) };
          })(S.bars.length ? S.bars[S.bars.length - 1].t : null),
          zones: zones.zones.length,
          volumeProfileBins: vprofile.rows.length,
          volumeProfileMark: vprofile.mark && vprofile.mark.label,
          valueArea: [band._lo, band._hi],
          levels: S.priceLines.map(function (l) {
            return l.options().title;
          }),
          markers: S.markersShown,
          markerSelected: S.markerSel,
          callouts: callouts.centers,
          // on the series carrying the price axis, as a click reads it
          priceTop: (heat.h ? timeline : candles).coordinateToPrice(0),
          priceBottom: (heat.h ? timeline : candles).coordinateToPrice(
            Math.max(1, plot.clientHeight - 30),
          ),
        };
      },
      // where a price's profile row is drawn, in page coordinates (tests click it as a user would):
      // the middle of the profile's band, clear of the pane edge the price axis moves as it settles
      profilePoint: function (price) {
        var y = candles.priceToCoordinate(price),
          r = plot.getBoundingClientRect();
        return y == null
          ? null
          : { x: r.left + chart.timeScale().width() * (1 - profile.frac / 2), y: r.top + y };
      },
      // the rows and the served scale (largest |value|) of each profile
      setProfile: function (rows, scale, style) {
        profile.set(rows, scale, style);
      },
      // the volume profile's rows, and optionally one marked price {price, label, color} (its POC)
      setVolumeProfile: function (rows, scale, mark) {
        vprofile.set(rows, scale, "bars", mark);
      },
      // the default view starts at this served time (e.g. the session's open); null: the newest bars
      setViewFrom: function (ts) {
        S.viewFrom = ts == null ? null : Number(ts);
        showRecent();
      },
      setZones: function (list) {
        zones.set(list);
      },
      // the book heatmap ({cells, bucket_ts, bucket_ct, bucket_ticks, max_size, display_lo,
      // display_hi} as served) or null: its buckets become the time axis
      setHeatmap: function (h) {
        heat.set(h, P.up, P.down, P.ink3);
        heldLabels(
          barLabels,
          (h ? h.bucket_ts : []).map(function (t, i) {
            return [t, { ticks: h.bucket_ticks[i], full: h.bucket_ct[i] }];
          }),
          formingLabels,
        );
        // the axes need series values to exist: the first bucket carries the served window's low,
        // the last its high, on an invisible line (sizing only; never drawn, labelled or read)
        var last = h ? h.bucket_ts.length - 1 : -1;
        timeline.setData(
          (h ? h.bucket_ts : []).map(function (t, i) {
            return i === 0
              ? { time: t, value: h.display_lo }
              : i === last
                ? { time: t, value: h.display_hi }
                : { time: t };
          }),
        );
        // fitted when new (its ticker and venue); its next frames keep the operator's view
        var key = h ? h.ticker + "|" + h.venue : null;
        if (key !== S.heatKey) {
          S.heatKey = key;
          chart.priceScale("right").applyOptions({ autoScale: true });
          chart.timeScale().fitContent();
        }
      },
      selectProfile: function (price) {
        profile.select(price);
      },
    };
    return api;
  }

  // The timeframes every chart offers, and the bars each asks the bars panel for.
  var TFS = [
    { id: "1", lbl: "1m" },
    { id: "3", lbl: "3m" },
    { id: "5", lbl: "5m" },
    { id: "15", lbl: "15m" },
    { id: "30", lbl: "30m" },
    { id: "60", lbl: "1h" },
    { id: "D", lbl: "D" },
  ];
  var BARS_LIMIT = { 1: 1200, 3: 2000, 5: 3000, 15: 6000, 30: 9000, 60: 12000, D: 12000 };

  // The one chart toolbar, TradingView's: the timeframes (when the page passes onTf), candles or
  // line, the crosshair / horizontal-line / trend-line tools, undo, clear, reset, screenshot and
  // full screen. o: {tf, onTf(tf), styleKey (the viewer's candles/line choice, kept per chart)}.
  // Returns {setTf(tf), slot}: `slot` is where a page adds its own controls.
  function toolbar(el, api, o) {
    var style = o.styleKey ? pref(o.styleKey, "candles") : "candles";
    var btn = function (attr, title, html, cls) {
      return (
        '<button type="button" class="tvc-tb' +
        (cls ? " " + cls : "") +
        '" ' +
        attr +
        ' title="' +
        title +
        '">' +
        html +
        "</button>"
      );
    };
    el.classList.add("tvc-toolbar");
    el.innerHTML =
      (o.onTf
        ? '<div class="tvc-tfs">' +
          TFS.map(function (t) {
            return btn('data-tf="' + t.id + '"', t.lbl, t.lbl);
          }).join("") +
          '</div><span class="tvc-sep"></span>'
        : "") +
      btn('data-act="style"', "Candles or line", "Line") +
      '<span class="tvc-sep"></span>' +
      btn('data-tool="cursor"', "Crosshair (Esc)", "&#10010;", "tvc-tool") +
      btn('data-tool="hline"', "Horizontal line (Alt+H)", "&#8212;", "tvc-tool") +
      btn('data-tool="trend"', "Trend line (Alt+T)", "&#8725;", "tvc-tool") +
      btn('data-act="undo"', "Undo drawing (Ctrl+Z)", "&#8630;") +
      btn('data-act="clear"', "Remove all drawings", "&#10005;") +
      '<span class="tvc-slot"></span><span class="tvc-grow"></span>' +
      btn('data-act="reset"', "Reset chart (Alt+R)", "&#10227;") +
      btn('data-act="shot"', "Save a PNG of the chart", "&#128247;") +
      btn('data-act="full"', "Full screen", "&#9974;");
    function setTf(tf) {
      el.querySelectorAll("[data-tf]").forEach(function (b) {
        b.classList.toggle("on", b.getAttribute("data-tf") === tf);
      });
    }
    function paintStyle() {
      api.setStyle(style);
      el.querySelector('[data-act="style"]').classList.toggle("on", style === "line");
    }
    el.addEventListener("click", function (e) {
      var b = e.target.closest("button");
      if (!b) return;
      if (b.hasAttribute("data-tf")) {
        setTf(b.getAttribute("data-tf"));
        o.onTf(b.getAttribute("data-tf"));
        return;
      }
      if (b.hasAttribute("data-tool")) {
        api.setTool(b.getAttribute("data-tool"));
        return;
      }
      var a = b.getAttribute("data-act");
      if (a === "style") {
        style = style === "line" ? "candles" : "line";
        if (o.styleKey) setPref(o.styleKey, style);
        paintStyle();
      } else if (a === "undo") api.undo();
      else if (a === "clear") api.clearDrawings();
      else if (a === "reset") api.resetAll();
      else if (a === "shot") api.screenshot();
      else if (a === "full") api.fullscreen();
    });
    api.onTool(function (t) {
      el.querySelectorAll("[data-tool]").forEach(function (b) {
        b.classList.toggle("on", b.getAttribute("data-tool") === t);
      });
    });
    if (o.onTf) setTf(o.tf);
    paintStyle();
    return { setTf: setTf, slot: el.querySelector(".tvc-slot") };
  }

  window.EdTvChart = {
    create: create,
    toolbar: toolbar,
    TFS: TFS,
    BARS_LIMIT: BARS_LIMIT,
    alpha: alpha,
  };
})();

/* Trade Desk / "Matrix Report Card": the `report_card` panel of the selected ticker as served
   (push.report_card), how the Confluence matrix's calls did against what the price did. Every
   word, number, tone and place is the program's; this module draws them and computes nothing. */
(function () {
  "use strict";

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;

  function isReportCard() {
    var s = window.EdShell.getState();
    return s.workspace === "trade-desk" && s.subview === "report-card";
  }
  // a served reason or note as a hover; none with none
  function hover(words) {
    return words ? ' title="' + esc(words) + '"' : "";
  }
  // a served percent as a CSS or SVG length
  function pct(value) {
    return Number(value) + "%";
  }
  // a tile's head, count line and big value: a value not judged is a dash that says why
  function tileHead(tile) {
    return (
      "<h2>" +
      esc(tile.tile_title) +
      '</h2><div class="rc-q">' +
      esc(tile.tile_calls_text) +
      '</div><div class="rc-big ' +
      esc(tile.tile_tone) +
      '"' +
      hover(tile.tile_reason) +
      ">" +
      esc(orDash(tile.tile_value_text)) +
      "</div>"
    );
  }
  // one error bar: its name, its served width and its served number
  function errorBar(name, kind, width, text) {
    return (
      '<div class="rc-pair"><span>' +
      name +
      '</span><div class="rc-track">' +
      (width == null ? "" : '<i class="' + kind + '" style="width:' + pct(width) + '"></i>') +
      "</div><span>" +
      esc(orDash(text)) +
      "</span></div>"
    );
  }
  function scoreTile(tile) {
    return (
      '<div class="rc-panel">' +
      tileHead(tile) +
      '<div class="rc-sub">than the plain odds</div>' +
      errorBar("matrix error", "rc-matrix", tile.brier_width_pct, tile.brier_text) +
      errorBar("plain odds", "rc-plain", tile.brier_baseline_width_pct, tile.brier_baseline_text) +
      "</div>"
    );
  }
  function holdTile(tile) {
    return (
      '<div class="rc-panel">' +
      tileHead(tile) +
      '<div class="rc-sub">' +
      esc(orDash(tile.tile_sub_text)) +
      '</div><div class="rc-ev" id="rcTouches">' +
      tile.touch_tones
        .map(function (tone) {
          return '<i class="' + esc(tone) + '"></i>';
        })
        .join("") +
      '</div><div class="rc-sub rc-dim">each square is one touch, in time order</div></div>'
    );
  }
  // a served word in its served tone; nothing for a word not served
  function toned(word, tone) {
    return word == null ? "" : ' <span class="' + esc(tone) + '">' + esc(word) + "</span>";
  }
  // one direction call: what it said, then the move that followed and its verdict once judged
  function wayLine(line) {
    return (
      '<div class="rc-sub"' +
      hover(line.way_hover) +
      ">" +
      esc(line.way_said_text) +
      toned(line.way_move_text, line.way_move_tone) +
      toned(line.way_right_text, line.way_right_tone) +
      "</div>"
    );
  }
  function wayTile(tile) {
    return (
      '<div class="rc-panel">' +
      tileHead(tile) +
      '<div class="rc-ways">' +
      tile.way_lines.map(wayLine).join("") +
      "</div></div>"
    );
  }

  // the chart of said against happened: the plot is an inner SVG, 420 by 270 at (50, 20), so a
  // served percent is a place in it as it stands; each grid mark with its place from the top
  var MARKS = [
    ["0%", "100%"],
    ["20%", "80%"],
    ["40%", "60%"],
    ["60%", "40%"],
    ["80%", "20%"],
    ["100%", "0%"],
  ];
  function gridLine(mark) {
    return (
      '<line class="rc-grid" x1="' +
      mark[0] +
      '" y1="0" x2="' +
      mark[0] +
      '" y2="100%"/><line class="rc-grid" x1="0" y1="' +
      mark[1] +
      '" x2="100%" y2="' +
      mark[1] +
      '"/>'
    );
  }
  function saidLabel(mark) {
    return '<text x="' + mark[0] + '" y="12" text-anchor="middle">' + mark[0] + "</text>";
  }
  function happenedLabel(mark) {
    return '<text x="44" y="' + mark[1] + '" dy="4" text-anchor="end">' + mark[0] + "</text>";
  }
  function chartDot(dot) {
    return (
      '<circle class="rc-dot ' +
      esc(dot.dot_kind) +
      '" cx="' +
      pct(dot.at_x_pct) +
      '" cy="' +
      pct(dot.at_y_pct) +
      '" r="' +
      Number(dot.dot_radius) +
      '"><title>' +
      esc(dot.dot_hover) +
      "</title></circle>"
    );
  }
  function chart(dots) {
    return (
      '<svg id="rcChart" width="490" height="330" role="img" ' +
      'aria-label="Calibration chart: said versus happened">' +
      '<svg x="50" y="20" width="420" height="270" overflow="visible">' +
      '<rect class="rc-plot" width="100%" height="100%"/>' +
      MARKS.map(gridLine).join("") +
      '<line class="rc-honest" x1="0" y1="100%" x2="100%" y2="0"/>' +
      dots.map(chartDot).join("") +
      '</svg><svg x="50" y="294" width="420" height="20" overflow="visible">' +
      MARKS.map(saidLabel).join("") +
      '</svg><svg x="0" y="20" width="50" height="270" overflow="visible">' +
      MARKS.map(happenedLabel).join("") +
      "</svg>" +
      '<text x="260" y="326" text-anchor="middle">the matrix said</text>' +
      '<text x="14" y="158" transform="rotate(-90 14 158)" text-anchor="middle">' +
      "it happened</text>" +
      '<circle class="rc-dot near" cx="66" cy="36" r="6"/><text x="78" y="40">next 15 minutes' +
      '</text><circle class="rc-dot close" cx="66" cy="56" r="6"/>' +
      '<text x="78" y="60">by the close</text><text x="66" y="80">bigger dot: more calls</text>' +
      "</svg>"
    );
  }

  function strikeLine(line) {
    return (
      '<tr><td class="rc-l">' +
      esc(line.strikePrice_text) +
      "</td><td>" +
      esc(orDash(line.said_touch_text)) +
      '</td><td class="rc-l">' +
      esc(orDash(line.touched_text)) +
      "</td><td>" +
      esc(orDash(line.said_hold_text)) +
      '</td><td class="rc-l">' +
      esc(orDash(line.did_text)) +
      toned(line.did_right_text, line.did_right_tone) +
      '</td><td class="rc-l">' +
      esc(orDash(line.hold_read_text)) +
      '</td><td class="rc-l"><span class="rc-chip ' +
      esc(line.record_grade_tone) +
      '"' +
      hover(line.record_grade_reason) +
      ">" +
      esc(orDash(line.record_grade_text)) +
      "</span></td></tr>"
    );
  }
  function byStrike(d) {
    return (
      '<div class="rc-panel"><h2>By strike</h2><div class="rc-q">' +
      esc(d.strikes_said_text) +
      '</div><table class="rc-table"><thead><tr><th class="rc-l">Strike</th><th>Said touch</th>' +
      '<th class="rc-l">Touched</th><th>Said hold</th><th class="rc-l">What it did</th>' +
      '<th class="rc-l">Read</th><th class="rc-l">Grade after today</th></tr></thead>' +
      '<tbody id="rcStrikes">' +
      d.strike_lines.map(strikeLine).join("") +
      '</tbody></table><h2 class="rc-next">The record so far</h2><div class="rc-q">one square a ' +
      "day: green beat the plain odds, red did not; an outline is a partial day, left out of the " +
      "averages. A row's grade comes from the whole record, never from one day.</div>" +
      '<div class="rc-days" id="rcDays">' +
      d.record_days
        .map(function (day) {
          return '<i class="' + esc(day.day_tone) + '"' + hover(day.day_hover) + "></i>";
        })
        .join("") +
      "</div></div>"
    );
  }

  // a tweak line's gauge: its green zone, its middle mark, the record's dot and today's
  function gauge(line) {
    return (
      '<svg class="rc-gauge" width="220" height="18"><rect class="rc-rail" x="0" y="5" ' +
      'width="100%" height="8" rx="2"/><rect class="rc-zone" x="' +
      pct(line.zone_from_pct) +
      '" y="5" width="' +
      pct(line.zone_width_pct) +
      '" height="8"/><line class="rc-middle" x1="' +
      pct(line.middle_at_pct) +
      '" y1="1" x2="' +
      pct(line.middle_at_pct) +
      '" y2="17"/>' +
      (line.record_at_pct == null
        ? ""
        : '<circle class="rc-record" cx="' + pct(line.record_at_pct) + '" cy="9" r="6"/>') +
      (line.today_at_pct == null
        ? ""
        : '<circle class="rc-today" cx="' + pct(line.today_at_pct) + '" cy="9" r="4"/>') +
      "</svg>"
    );
  }
  function tweakLine(line) {
    return (
      '<tr><td class="rc-l"><b>' +
      esc(line.tweak_part) +
      '</b></td><td class="rc-l rc-dim">' +
      esc(line.tweak_test) +
      '</td><td class="rc-l">' +
      gauge(line) +
      "</td><td>" +
      esc(orDash(line.today_text)) +
      "</td><td>" +
      esc(orDash(line.record_text)) +
      "</td><td>" +
      esc(orDash(line.full_days_text)) +
      '</td><td class="rc-l"><span class="rc-chip ' +
      esc(line.tweak_tone) +
      '">' +
      esc(orDash(line.tweak_status)) +
      '</span></td><td class="rc-l rc-wrap">' +
      esc(line.todo_text) +
      "</td></tr>"
    );
  }
  function tweaks(d) {
    return (
      '<div class="rc-panel rc-tweaks"><h2>What to tweak</h2><div class="rc-q">' +
      esc(d.tweak_rule_text) +
      '</div><table class="rc-table"><thead><tr><th class="rc-l">Part of the ' +
      'method</th><th class="rc-l">The test</th><th class="rc-l">Today (white) and the record ' +
      '(blue)</th><th>Today</th><th>Record</th><th>Full days</th><th class="rc-l">Status</th>' +
      '<th class="rc-l">What to do</th></tr></thead><tbody id="rcTweaks">' +
      d.tweak_lines.map(tweakLine).join("") +
      "</tbody></table></div>"
    );
  }

  // the dealer position's morning check: the share of strikes matched, or why there is none
  function position(d) {
    return (
      '<div class="rc-panel rc-position"' +
      hover(
        "Each morning Schwab publishes the new open interest. It is compared with what the " +
          "dealers' position was estimated to have become from the trades of the session before. " +
          "Match: the share of strikes where the estimated change has the same sign as the real change.",
      ) +
      '><h2>Dealer position, checked each morning</h2><div class="rc-big" id="rcPosition">' +
      esc(orDash(d.position_match_text)) +
      '</div><div class="rc-q" id="rcPositionSaid">' +
      esc(d.position_match_said) +
      "</div></div>"
    );
  }

  // each family of the model, graded forward: the model with it against the same run
  // without it, a served line a family a score, each session of it on the line's hover
  function families(d) {
    return (
      '<div class="rc-panel rc-families"><h2>Each family, graded forward</h2>' +
      '<div class="rc-q" id="rcFamiliesSaid">' +
      esc(d.family_rule_text) +
      '</div><div class="rc-ways" id="rcFamilies">' +
      d.family_lines.map(wayLine).join("") +
      "</div></div>"
    );
  }

  var KEY =
    '<div class="rc-key"><span><i class="rc-bar rc-matrix"></i>the matrix</span>' +
    '<span><i class="rc-bar rc-plain"></i>the plain odds: no flow, no dealers</span>' +
    '<span><i class="rc-sq pos"></i>called right</span>' +
    '<span><i class="rc-sq neg"></i>called wrong</span>' +
    '<span class="rc-dim">error is the Brier score: 0 is perfect, lower is better</span></div>';

  function draw(d) {
    var box = document.getElementById("rcBody");
    if (!box) return;
    box.innerHTML =
      '<div class="rc"><div class="rc-head"><h1>' +
      esc(d.ticker) +
      ' Confluence: how the matrix did this session</h1><span class="rc-meta" id="rcSession">' +
      esc(d.session_text) +
      '</span></div><div class="rc-verdict ' +
      esc(d.verdict_tone) +
      '" id="rcVerdict"><b class="' +
      esc(d.verdict_tone) +
      '">' +
      esc(d.verdict_lead_text) +
      "</b> " +
      esc(d.verdict_rest_text) +
      '</div><div class="rc-tiles">' +
      scoreTile(d.near_tile) +
      scoreTile(d.close_tile) +
      holdTile(d.hold_tile) +
      wayTile(d.way_tile) +
      '</div><div class="rc-row2"><div class="rc-panel"><h2>Did the percentages mean what they ' +
      'said?</h2><div class="rc-q">When the matrix said 70%, did it happen about 70% of the ' +
      "time? Dots on the line are honest.</div>" +
      chart(d.chart_dots) +
      "</div>" +
      byStrike(d) +
      "</div>" +
      tweaks(d) +
      position(d) +
      families(d) +
      KEY +
      "</div>";
  }

  // the selected ticker's only: the shell sends no panel of another (ed-core.js, by its served key)
  document.addEventListener("ed:panel", function (e) {
    if (e.detail.type === "report_card" && isReportCard()) draw(e.detail);
  });
  function ask() {
    window.EdShell.showPanel("report_card", isReportCard() ? {} : null);
  }
  document.addEventListener("ed:view", ask);
  // a new ticker: nothing of the last one's, the served words for a panel on its way
  document.addEventListener("ed:ticker", function () {
    var box = document.getElementById("rcBody");
    if (box) window.EdShell.placeholder(box, window.EdShell.pageWords.loading_text);
    ask();
  });
})();

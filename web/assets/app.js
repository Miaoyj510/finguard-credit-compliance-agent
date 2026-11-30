/* FinGuard 界面交互（原生 JS，无依赖） */
(function () {
  "use strict";

  /* ---------- 轻提示 ---------- */
  var toastEl = null;
  function toast(msg) {
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.className = "toast";
      toastEl.setAttribute("role", "status");
      toastEl.setAttribute("aria-live", "polite");
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    window.clearTimeout(toast._t);
    toast._t = window.setTimeout(function () { toastEl.classList.remove("show"); }, 2600);
  }

  /* ---------- 闸门倒计时 ---------- */
  function tickTimers() {
    var nodes = document.querySelectorAll("[data-deadline]");
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var end = new Date(el.getAttribute("data-deadline")).getTime();
      var now = new Date(el.getAttribute("data-now")).getTime();
      var left = Math.floor((end - now) / 3600000);
      el.textContent = (left > 0 ? "剩余 " + left + " 小时" : "已超时 " + Math.abs(left) + " 小时");
      el.classList.toggle("overdue", left <= 0);
    }
  }

  /* ---------- 预警等级筛选 ---------- */
  function initFilter() {
    var seg = document.querySelector("[data-filter-level]");
    if (!seg) return;
    var rows = document.querySelectorAll("[data-level]");
    seg.addEventListener("click", function (ev) {
      var btn = ev.target.closest("button[data-level-target]");
      if (!btn) return;
      var level = btn.getAttribute("data-level-target");
      for (var i = 0; i < seg.querySelectorAll("button").length; i++) {
        seg.querySelectorAll("button")[i].setAttribute("aria-pressed", "false");
      }
      btn.setAttribute("aria-pressed", "true");
      for (var j = 0; j < rows.length; j++) {
        var ok = level === "all" || rows[j].getAttribute("data-level") === level;
        rows[j].style.display = ok ? "" : "none";
      }
      var live = document.getElementById("filter-status");
      if (live) {
        var n = document.querySelectorAll('[data-level]:not([style*="display: none"])').length;
        live.textContent = (level === "all" ? "全部" : level) + "级别预警 " + n + " 条";
      }
    });
  }

  /* ---------- 签核 / 处置动作（原型：本地反馈，不落库） ---------- */
  function initActions() {
    document.addEventListener("click", function (ev) {
      var sign = ev.target.closest("[data-action='sign']");
      if (sign) {
        var gate = sign.getAttribute("data-gate") || "GATE-A";
        /* 评审修复 R-F3：原型也要守住职责分离的演示口径——
           当前账号的岗位与闸门不匹配时，签核动作必须被拒并说明理由，
           而不是让任何访客都能点出「已签核」。真实校验在后端（FR-GATE-02）。 */
        var who = SCOPE[currentAccount()];
        if (!who || who.gate !== gate) {
          toast("职责分离：当前账号无 " + gate + " 签核资格（FR-GATE-02/03）");
          return;
        }
        var bar = sign.closest(".gate-bar");
        if (bar) {
          var badge = bar.querySelector("[data-gate-state]");
          if (badge) {
            badge.className = "badge badge-success";
            badge.textContent = "已签核";
          }
          var btn = bar.querySelector("[data-action='sign']");
          if (btn) { btn.disabled = true; btn.textContent = "已签核"; }
        }
        toast(gate + " 已签核（原型演示，未落库）");
        return;
      }
      var amend = ev.target.closest("[data-action='amend']");
      if (amend) {
        toast("进入「改写并留痕」——原始意见与修改后意见将双版本入卷宗");
        return;
      }
      var dismiss = ev.target.closest("[data-action='dismiss']");
      if (dismiss) {
        toast("已发起驳回补件：该条意见转为「未判定」，需补件后重跑");
        return;
      }
      var adopt = ev.target.closest("[data-action='adopt']");
      if (adopt) {
        /* PRD 10.2.1 操作三枚之一；采纳/驳回是采纳率（P-01/V4）与误报率的分子来源 */
        toast("该条意见已采纳（原型演示）：采纳动作将计入采纳率口径（PRD 12.2 P-01/V4）");
        return;
      }
      var exp = ev.target.closest("[data-action='export']");
      if (exp) {
        toast("原型演示：取证包/PDF/结构化导出在切片 9 落盘后启用（含逐层内容哈希清单）");
        return;
      }
      var disp = ev.target.closest("[data-action='dispose']");
      if (disp) {
        var label = disp.getAttribute("data-disposition");
        var id = disp.getAttribute("data-alert");
        var wrap = disp.closest("[data-disposition-group]");
        if (wrap) {
          var btns = wrap.querySelectorAll("button");
          for (var i = 0; i < btns.length; i++) {
            btns[i].setAttribute("aria-pressed", "false");
            btns[i].classList.remove("btn-primary");
          }
          disp.setAttribute("aria-pressed", "true");
          disp.classList.add("btn-primary");
        }
        toast("预警 " + id + " 拟处置为「" + label + "」，须经 GATE-C 签核后方可生效");
        return;
      }
    });
  }

  /* ---------- 裁决表单：理由必填（就近报错） ---------- */
  function initAdjudication() {
    var form = document.querySelector("[data-adjudication]");
    if (!form) return;
    var reason = form.querySelector("textarea");
    var err = form.querySelector(".err");
    var submit = form.querySelector("[data-action='adjudicate']");
    function validate() {
      var ok = reason.value.trim().length > 0;
      if (err) err.classList.toggle("show", !ok);
      if (submit) submit.disabled = !ok;
      return ok;
    }
    reason.addEventListener("input", validate);
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (!validate()) { reason.focus(); return; }
      var picked = form.querySelector("input[name='value']:checked");
      toast("裁决已提交：" + (picked ? picked.value : "") + "（原型演示）");
    });
    validate();
  }

  /* ---------- 时间轴：闸门节点不可跳过 ---------- */
  function actNode(node) {
    if (node.getAttribute("data-future") === "true") {
      toast("该阶段尚未发生：本案未进入贷后循环（PRD 8.5 POST_LOOP 之后）");
      return;
    }
    if (node.getAttribute("aria-disabled") === "true") {
      toast("人工闸门：不可绕过，请查看该闸门的签核与升级记录");
      return;
    }
    var all = document.querySelectorAll(".tl-node");
    for (var j = 0; j < all.length; j++) { all[j].setAttribute("aria-current", "false"); }
    node.setAttribute("aria-current", "true");
    var panel = document.getElementById("snapshot-title");
    if (panel) panel.textContent = node.getAttribute("data-label") || node.textContent.trim();
  }

  function initTimeline() {
    var nodes = document.querySelectorAll(".tl-node");
    for (var i = 0; i < nodes.length; i++) {
      (function (node) {
        node.addEventListener("click", function () { actNode(node); });
        /* 评审修复 R-F8：时间轴是交互控件，必须键盘可达 */
        node.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
            ev.preventDefault();
            actNode(node);
          }
        });
      })(nodes[i]);
    }
  }

  /* ---------- 侧栏当前用户（身份以服务端会话为准 · 切片 9.3-b） ----------
     ⚠ 身份**不再由前端推导**：此前页内有一张「账号 → 岗位」对照表，
     在地址栏敲个 u-001 就能变成「内控合规审查岗」——那正是评审意见 A5
     说的「演示登录路径」。现在岗位、层级、可签核闸门**全部来自服务端会话**
     （GET /api/session）。拿不到会话就是「未登录」，
     且签核按钮**默认禁用**（fail-closed），不是默认放行。 */
  var SESSION = null;

  function fetchSession() {
    if (!window.fetch) { return Promise.resolve(null); }
    return fetch("/api/session", {
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    }).then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }

  /* 评审修复 R-F3：资格指示与签核按钮跟随**服务端会话**的岗位。
     岗位与可签核闸门来自 PRD 9.4 权限矩阵（服务端下发），前端不猜。 */
  function applyGateQualification(session) {
    var gates = (session && session.sign_gates) || [];
    var role = session ? session.role : "";
    var account = session ? session.account_id : "";
    var signs = document.querySelectorAll("[data-action='sign']");
    for (var i = 0; i < signs.length; i++) {
      var gate = signs[i].getAttribute("data-gate") || "GATE-A";
      var bar = signs[i].closest(".gate-bar");
      var qual = bar ? bar.querySelector(".g-qual") : null;
      var ok = gates.indexOf(gate) >= 0;
      if (qual) {
        qual.classList.remove("no");
        if (ok) {
          qual.textContent = "当前签核人资格：" + role + "（" + account + "）";
        } else {
          qual.classList.add("no");
          qual.textContent = account
            ? "当前账号（" + account + "）无 " + gate + " 签核资格 · 职责分离"
            : "未登录 · 签核须先登录并按岗位授权（FR-GATE-02）";
        }
      }
      signs[i].disabled = !ok;
    }
  }

  function initUser(session) {
    var side = document.querySelector(".side");
    if (!side) return;
    var box = document.createElement("div");
    box.className = "side-user";
    box.setAttribute("data-current-user", session ? session.account_id : "");
    var account = session ? session.account_id : "";
    var avatar = document.createElement("span");
    avatar.className = "avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = account ? account.slice(-1).toUpperCase() : "?";
    var wrap = document.createElement("div");
    wrap.className = "u-top";
    var name = document.createElement("span");
    name.className = "u-name";
    name.textContent = session ? (session.display_name || account) : "未登录";
    var roleLine = document.createElement("div");
    roleLine.className = "u-role";
    roleLine.textContent = session ? session.role : "请先登录后再操作";
    wrap.appendChild(avatar);
    wrap.appendChild(name);
    box.appendChild(wrap);
    box.appendChild(roleLine);
    if (session) {
      var scope = document.createElement("div");
      scope.className = "u-scope";
      scope.textContent = "权限范围：";
      var b = document.createElement("b");
      var gates = session.sign_gates || [];
      b.textContent = gates.length ? ("可签核 " + gates.join(" / ")) : "只读（无签核权）";
      scope.appendChild(b);
      var lv = document.createElement("div");
      lv.textContent = "授权层级 " + session.authority_level;
      scope.appendChild(lv);
      box.appendChild(scope);
    }
    /* 退出：先撤销服务端会话（会话撤销后 Cookie 即失效），再回登录页。 */
    var out = document.createElement("button");
    out.type = "button";
    out.className = "u-out";
    out.textContent = session ? "切换账号 / 退出" : "去登录";
    out.addEventListener("click", function () {
      if (session && window.fetch) {
        fetch("/api/session", { method: "DELETE", credentials: "same-origin" })
          .catch(function () { /* 忽略：本地跳转照常 */ });
      }
      window.location.href = "login.html";
    });
    box.appendChild(out);
    side.appendChild(box);
  }

  /* ---------- API 读取层（切片 9.8：界面接真数据） ----------
     页面数据**一律来自只读 API**（同源、带会话）：
       · 拿不到会话 → 跳登录页（登录态在服务端，前端不猜）；
       · 拿得到会话但库里没数据 → 显示**空态**并指路，不拿示意数据冒充真实数据。
     ⚠ 示意数据（静态写死的那几行）保留但**明确标注**「界面示意」——
       两者混在一起，答辩时说不清哪行是真的。 */
  var FG = {
    get: function (path) {
      if (!window.fetch) { return Promise.resolve(null); }
      return fetch(path, {
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      }).then(function (r) { return r.ok ? r.json() : null; })
        .catch(function () { return null; });
    },
    esc: function (text) {
      return String(text === undefined || text === null ? "" : text)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    },
    stage: function (stage) {
      var map = {
        S0: "受理", S1: "事实层", S2: "规则绑定", S3: "审查意见",
        GATE_A: "GATE-A 待签核", GATE_B: "GATE-B 待签核", GATE_C: "GATE-C 待签核",
        S4: "放行", S5: "处置", S6: "归档"
      };
      return map[stage] || stage || "—";
    },
    badge: function (stage) {
      if (stage === "GATE_A" || stage === "GATE_B" || stage === "GATE_C") {
        return '<span class="badge badge-warning">' + FG.esc(FG.stage(stage)) + "</span>";
      }
      if (stage === "S6") { return '<span class="badge badge-success">' + FG.esc(FG.stage(stage)) + "</span>"; }
      return '<span class="badge badge-primary">' + FG.esc(FG.stage(stage)) + "</span>";
    }
  };

  function initCasesPage() {
    var body = document.getElementById("case-rows");
    var empty = document.getElementById("case-empty");
    var count = document.getElementById("case-count");
    FG.get("/api/session").then(function (session) {
      if (!session) { window.location.href = "login.html"; return; }
      return FG.get("/api/cases").then(function (data) {
        if (!data) { if (empty) { empty.hidden = false; } return; }
        var cases = data.cases || [];
        if (count) { count.textContent = "共 " + cases.length + " 件（来自服务端只读 API）"; }
        if (!cases.length) {
          if (empty) { empty.hidden = false; }
          return;
        }
        if (empty) { empty.hidden = true; }
        var html = "";
        for (var i = 0; i < cases.length; i++) {
          var c = cases[i];
          html += "<tr>"
            + '<td class="mono">' + FG.esc(c.case_id) + "</td>"
            + "<td>" + FG.esc(c.product_type) + "</td>"
            + "<td>" + FG.esc(c.org_level) + "</td>"
            + '<td class="mono">' + FG.esc(c.business_date) + "</td>"
            + "<td>" + FG.badge(c.stage) + "</td>"
            + '<td class="mono">—</td>'
            + '<td><a class="btn btn-sm" href="workbench.html?case_id='
            + encodeURIComponent(c.case_id) + '">打开工作台</a></td>'
            + "</tr>";
        }
        body.innerHTML = html;
      });
    });
  }

  function initWorkbenchPage() {
    var host = document.getElementById("wb-real");
    if (!host) { return; }
    var wanted = new URLSearchParams(window.location.search).get("case_id") || "";
    FG.get("/api/session").then(function (session) {
      if (!session) { window.location.href = "login.html"; return; }
      var pick = function (cases) {
        var list = cases || [];
        if (!list.length) { return null; }
        if (wanted) {
          for (var i = 0; i < list.length; i++) {
            if (list[i].case_id === wanted) { return list[i]; }
          }
        }
        return list[0];
      };
      return FG.get("/api/cases").then(function (data) {
        var target = pick((data || {}).cases);
        if (!target) {
          host.innerHTML = '<p class="muted">库里还没有案件。先跑 '
            + "<code>python scripts/demo_sign_flow.py</code> 造一件，"
            + "再回来刷新。</p>";
          return;
        }
        var id = encodeURIComponent(target.case_id);
        return Promise.all([
          FG.get("/api/cases/" + id),
          FG.get("/api/cases/" + id + "/signatures")
        ]).then(function (both) {
          var detail = both[0] || {};
          var signatures = both[1] || {};
          var gates = signatures.gates || {};
          var gateHtml = "";
          var ids = Object.keys(gates).sort();
          for (var g = 0; g < ids.length; g++) {
            var rec = gates[ids[g]];
            gateHtml += "<tr>"
              + "<td>" + FG.esc(ids[g]) + "</td>"
              + "<td>" + FG.esc(rec.state) + "</td>"
              + "<td>" + FG.esc(rec.signed_by || "—") + "</td>"
              + "<td>" + FG.esc(rec.signed_at || "—") + "</td>"
              + "<td>" + (rec.signed_with_identity_token ? "已核验" : "未核验") + "</td>"
              + "</tr>";
          }
          var opinions = detail.opinions || [];
          var opHtml = "";
          for (var o = 0; o < opinions.length; o++) {
            var op = opinions[o];
            opHtml += "<tr>"
              + "<td>" + FG.esc(op.rule_id) + "</td>"
              + '<td class="mono">' + FG.esc(op.rule_version) + "</td>"
              + "<td>" + FG.esc(op.severity) + "</td>"
              + "<td>" + FG.esc((op.fact_refs || []).join("、")) + "</td>"
              + "</tr>";
          }
          var coverage = detail.coverage || {};
          host.innerHTML = ""
            + '<div class="card-head"><h2 class="card-title">真实案件（只读 API）</h2>'
            + '<span class="muted">' + FG.esc(detail.case_id || target.case_id) + "</span></div>"
            + '<div class="table-wrap"><table><thead><tr>'
            + "<th>字段</th><th>值</th></tr></thead><tbody>"
            + "<tr><td>产品 / 机构</td><td>" + FG.esc(detail.product_type) + " / "
            + FG.esc(detail.org_level) + "</td></tr>"
            + '<tr><td>业务发生日</td><td class="mono">' + FG.esc(detail.business_date) + "</td></tr>"
            + "<tr><td>阶段</td><td>" + FG.esc(FG.stage(detail.stage)) + "</td></tr>"
            + "<tr><td>覆盖度（已判定/不适用/未判定）</td><td class=\"mono\">"
            + FG.esc(coverage.judged) + " / " + FG.esc(coverage.not_applicable) + " / "
            + FG.esc(coverage.unresolved) + "</td></tr>"
            + "</tbody></table></div>"
            + '<div class="table-wrap" style="margin-top:var(--space-md)"><table><thead><tr>'
            + "<th>规则</th><th>版本</th><th>严重度</th><th>引用事实</th></tr></thead><tbody>"
            + (opHtml || '<tr><td colspan="4" class="muted">该案暂无意见</td></tr>')
            + "</tbody></table></div>"
            + '<div class="table-wrap" style="margin-top:var(--space-md)"><table><thead><tr>'
            + "<th>闸门</th><th>状态</th><th>签核人</th><th>时间</th><th>身份核验</th>"
            + "</tr></thead><tbody>"
            + (gateHtml || '<tr><td colspan="5" class="muted">暂无签核留痕</td></tr>')
            + "</tbody></table></div>";
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    /* 先按「未登录」处理：签核按钮默认禁用（fail-closed）；
       拿到服务端会话后再按岗位放开。 */
    applyGateQualification(null);
    fetchSession().then(function (session) {
      SESSION = session;
      initUser(session);
      applyGateQualification(session);
    });
    var page = document.body.getAttribute("data-page") || "";
    if (page === "cases") { initCasesPage(); }
    if (page === "workbench") { initWorkbenchPage(); }
    tickTimers();
    initFilter();
    initActions();
    initAdjudication();
    initTimeline();
  });
})();
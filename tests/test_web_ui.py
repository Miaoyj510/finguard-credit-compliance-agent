"""切片 7.5 · 界面原型断言（设计系统 + 五个页面）。

界面质量**不能只靠肉眼**——这组断言把它变成可回归的检查项，
对应 UI/UX Pro Max 的交付前检查清单。
"""
from __future__ import annotations

import io
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
DS = os.path.join(ROOT, "design-system", "finguard")

PAGES = ("index.html", "login.html", "workbench.html", "adjudication.html",
         "alerts.html", "replay.html")

#: 走应用外壳（侧栏 + 共享脚本）的业务页面；登录页是单栏独立页面
SHELL_PAGES = ("index.html", "workbench.html", "adjudication.html",
               "alerts.html", "replay.html")


def read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def page(name):
    return read(os.path.join(WEB, name))


#: 常见 emoji 区段（Emoji_Presentation / Extended_Pictographic）
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]"
)


class TestDesignSystem(unittest.TestCase):
    def test_主文件与四个页面覆盖齐备(self):
        self.assertTrue(os.path.isfile(os.path.join(DS, "MASTER.md")))
        for name in ("workbench", "adjudication", "alerts", "replay"):
            self.assertTrue(os.path.isfile(os.path.join(DS, "pages", name + ".md")))

    def test_主文件含配色字体与检查清单(self):
        m = read(os.path.join(DS, "MASTER.md"))
        for token in ("--color-primary", "IBM Plex Sans", "prefers-reduced-motion",
                      "交付前检查清单", "决策记录"):
            self.assertIn(token, m)

    def test_决策记录说明改了自动生成结果的哪些地方(self):
        m = read(os.path.join(DS, "MASTER.md"))
        i = m.find("决策记录")
        self.assertGreater(i, 0)
        section = m[i:]
        for token in ("Pattern", "深色", "Fira", "Tailwind"):
            self.assertIn(token, section)


class TestPagesExist(unittest.TestCase):
    def test_五个页面都存在且非空(self):
        for name in PAGES:
            path = os.path.join(WEB, name)
            self.assertTrue(os.path.isfile(path), name)
            self.assertGreater(os.path.getsize(path), 1500, name)

    def test_资源文件存在(self):
        for asset in ("assets/app.css", "assets/app.js"):
            self.assertTrue(os.path.isfile(os.path.join(WEB, asset)), asset)

    def test_每页有语言视口与标题(self):
        for name in PAGES:
            html = page(name)
            self.assertIn('lang="zh-CN"', html, name)
            self.assertIn('name="viewport"', html, name)
            self.assertIn("<title>", html, name)

    def test_每页引用共享样式(self):
        for name in PAGES:
            self.assertIn("assets/app.css", page(name), name)

    def test_业务页面引用共享脚本(self):
        """登录页是单栏独立页面，脚本内联；业务页面走共享 app.js。"""
        for name in SHELL_PAGES:
            self.assertIn("assets/app.js", page(name), name)

    def test_内部链接都指向存在的文件(self):
        for name in PAGES:
            html = page(name)
            for href in re.findall(r'href="([^"#][^"]*)"', html):
                if href.startswith("http"):
                    continue
                target = href.split("?")[0]
                self.assertTrue(
                    os.path.isfile(os.path.join(WEB, target)),
                    "%s 的链接 %s 指向不存在的文件" % (name, href),
                )


class TestAccessibility(unittest.TestCase):
    def test_没有用emoji当图标(self):
        for name in PAGES:
            hits = EMOJI_RE.findall(page(name))
            self.assertEqual(hits, [], "%s 出现 emoji %s" % (name, hits))

    def test_装饰性svg标记为aria_hidden(self):
        for name in PAGES:
            html = page(name)
            for tag in re.findall(r"<svg\b[^>]*>", html):
                self.assertTrue(
                    'aria-hidden="true"' in tag or "aria-label" in tag,
                    "%s 的 svg 缺少 aria-hidden 或 aria-label" % name,
                )

    def test_按钮都声明了type(self):
        for name in PAGES:
            for tag in re.findall(r"<button\b[^>]*>", page(name)):
                self.assertIn("type=", tag, "%s 的按钮缺 type" % name)

    def test_每页有唯一h1(self):
        import re
        for name in PAGES:
            n = len(re.findall(r"<h1[\s>]", page(name)))
            self.assertEqual(n, 1, name)

    def test_表格结构完整(self):
        for name in PAGES:
            html = page(name)
            if "<table>" in html:
                self.assertIn("<thead>", html, name)
                # 允许带属性（<tbody id="...">）——要的是「有 tbody 元素」，不是裸标签
                self.assertIn("<tbody", html, name)

    def test_覆盖度条有无障碍描述(self):
        html = page("workbench.html")
        self.assertIn('role="img"', html)
        self.assertIn("aria-label", html)

    def test_筛选状态用aria_live播报(self):
        html = page("alerts.html")
        self.assertIn('role="status"', html)
        self.assertIn('aria-atomic="true"', html)

    def test_闸门节点不可绕过有aria标记(self):
        html = page("replay.html")
        self.assertIn('aria-disabled="true"', html)
        self.assertIn("不可绕过", html)


class TestStateNotColorOnly(unittest.TestCase):
    def test_等级用文字表达(self):
        html = page("alerts.html")
        for token in ("高", "中", "低"):
            self.assertIn(token, html)
        self.assertIn("badge-danger", html)
        self.assertIn("badge-warning", html)

    def test_闸门用图标加文字(self):
        """闸门 = SVG 图标 + 文字，不用文字符号当图标。"""
        for name in ("workbench.html", "replay.html"):
            html = page(name)
            self.assertIn("GATE-A", html)
            self.assertIn("人工闸门", html)
            self.assertNotIn("⛔", html)

    def test_未判定用标签加原因码(self):
        html = page("workbench.html")
        self.assertIn("须人工判定", html)
        self.assertIn("NO_VERSION_MATCH", html)


class TestLoginPage(unittest.TestCase):
    """登录页：认证要求在 PRD 7.6.7⑩ 与 9.4，界面必须有入口。"""

    def setUp(self):
        self.html = page("login.html")

    def test_登录页存在且有表单(self):
        self.assertIn("<form", self.html)
        self.assertIn('id="login-form"', self.html)

    def test_输入框有可见标签并正确关联(self):
        for field, fid in (("账号（实名工号）", "account"), ("密码", "password")):
            self.assertIn('for="%s"' % fid, self.html, "%s 缺 label 关联" % field)
            self.assertIn('id="%s"' % fid, self.html)

    def test_不是只用placeholder当标签(self):
        """placeholder 不能替代 label（skill 规则 8）。

        账号框可以有 placeholder（但 label 必须可见）；
        密码框**不放** placeholder——切到明文后会变成"密码显示在框里"。
        """
        self.assertIn('for="account"', self.html)
        account_tag = self.html[self.html.index('id="account"'):][:260]
        self.assertIn("placeholder", account_tag)
        pw_tag = self.html[self.html.index('id="password"'):][:160]
        self.assertNotIn("placeholder", pw_tag)

    def test_有自动填充与密码类型(self):
        self.assertIn('autocomplete="username"', self.html)
        self.assertIn('autocomplete="current-password"', self.html)
        self.assertIn('type="password"', self.html)

    def test_密码可见切换有可访问名(self):
        self.assertIn('id="pw-toggle"', self.html)
        self.assertIn('aria-label="显示密码"', self.html)

    def test_声明演示环境与合成账号(self):
        """本地演示形态：必须说清账号是合成的，避免被当成真实客户数据。"""
        self.assertIn("本机演示环境", self.html)
        self.assertIn("合成数据", self.html)

    def test_演示账号与服务端预置账号一致(self):
        """登录页的演示按钮必须是**服务端真实存在的预置账号**。

        切片 9.3-b 之前，登录页的账号与页内那张「账号 → 岗位」对照表一一对应；
        现在岗位判定搬到了服务端（PRD 9.4 权限矩阵），对照表已删，
        于是演示按钮必须与 `scripts/seed_demo_accounts.py` 的账号表一致——
        否则点按钮填的账号在服务端根本不存在。
        """
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        seed = read(os.path.join(root, "scripts", "seed_demo_accounts.py"))
        seeded = set(re.findall(r'\("(FG-[A-Z0-9]+)",', seed))
        accounts = set(re.findall(r'data-account="([^"]+)"', self.html))
        self.assertTrue(seeded, "预置账号表为空")
        self.assertEqual(accounts, seeded, "登录页演示账号与服务端预置账号不一致")
        js = read(os.path.join(WEB, "assets", "app.js"))
        self.assertNotIn('"u-001"', js, "前端不应再有账号到岗位的本地对照表")

    def test_四个演示岗位对应三处闸门与只读岗(self):
        for token in ("合规审查岗", "风险研判岗", "贷后管理岗", "内审稽核岗",
                      "GATE-A", "GATE-B", "GATE-C"):
            self.assertIn(token, self.html)

    def test_绑定设备指纹的说明在(self):
        """FR-GATE-03：签核动作绑定设备指纹，登录即绑定。"""
        self.assertIn("设备指纹", self.html)

    def test_错误提示就近而非只在顶部(self):
        self.assertIn('class="err" id="login-err"', self.html)

    def test_输入框样式覆盖全部类型(self):
        """漏掉某个 type，表单宽度就会不一致（password 曾漏过）。"""
        css = read(os.path.join(WEB, "assets", "app.css"))
        block = css[css.index('input[type="radio"]'):]
        block = block[:block.index("}")]
        for tp in ("radio", "text", "password"):
            self.assertIn('input[type="%s"]' % tp, block, "输入框样式漏了 %s" % tp)

    def test_登录页是单栏居中(self):
        """登录页不是看板——单栏居中，表单宽度受限。"""
        self.assertIn(".login-shell", self.html)
        self.assertIn("place-items: center", self.html)
        self.assertIn("max-width: 420px", self.html)


class TestCssRules(unittest.TestCase):
    def setUp(self):
        self.css = read(os.path.join(WEB, "assets", "app.css"))

    def test_有焦点可见样式(self):
        self.assertIn(":focus-visible", self.css)
        self.assertNotIn("outline: none", self.css)
        self.assertNotIn("outline:none", self.css)

    def test_尊重减少动效偏好(self):
        self.assertIn("prefers-reduced-motion", self.css)

    def test_有打印样式(self):
        self.assertIn("@media print", self.css)

    def test_响应式断点齐备(self):
        for width in ("375px", "768px", "1024px", "1440px"):
            self.assertIn(width, self.css, "缺断点 %s" % width)

    def test_字号阶符合12到32(self):
        for token in ("--fs-xs: 12px", "--fs-sm: 14px", "--fs-base: 16px",
                      "--fs-lg: 18px", "--fs-xl: 24px", "--fs-2xl: 32px"):
            self.assertIn(token, self.css)

    def test_正文不使用低对比度的muted前景色(self):
        """muted-foreground 只作辅助标签，不得作为正文色。"""
        body_rule = self.css[self.css.index("body {"):self.css.index("body {") + 600]
        self.assertIn("color: var(--color-foreground)", body_rule)


class TestMonospaceFallback(unittest.TestCase):
    """等宽字体没有汉字——mono 栈缺中文回落就会出现"豆腐块"。

    这个坑是**渲染出来才看得到**的：静态断言查不出字形缺失，
    但答辩现场一旦缺字，整屏就都是方框。所以钉成断言。
    """

    def test_等宽字体栈含中文回落(self):
        css = read(os.path.join(WEB, "assets", "app.css"))
        mono = css[css.index("--font-mono:"):css.index("--font-mono:") + 220]
        for fallback in ("Microsoft YaHei", "PingFang SC"):
            self.assertIn(fallback, mono, "等宽字体栈缺中文回落 %s" % fallback)

    def test_等宽单元格不含中文(self):
        """中文必须排在 .mono 之外，否则回落到等宽字体就变方框。"""
        import re
        pat = re.compile(r'class="mono">([^<]*[\u4e00-\u9fff][^<]*)<')
        for name in PAGES:
            hits = pat.findall(page(name))
            self.assertEqual(hits, [], "%s 的等宽单元格含中文：%s" % (name, hits))


class TestOfflineAndPrint(unittest.TestCase):
    def test_没有外部脚本依赖(self):
        for name in PAGES:
            for src in re.findall(r'<script[^>]*src="([^"]+)"', page(name)):
                self.assertFalse(src.startswith("http"), "%s 引入了外部脚本" % name)

    def test_字体有中文回落(self):
        css = read(os.path.join(WEB, "assets", "app.css"))
        for fallback in ("Microsoft YaHei", "PingFang SC", "Noto Sans SC"):
            self.assertIn(fallback, css)

    def test_等宽字体用于编号与金额(self):
        css = read(os.path.join(WEB, "assets", "app.css"))
        self.assertIn("--font-mono", css)
        for name in SHELL_PAGES:
            self.assertIn('class="mono"', page(name), name)


class TestPrdAlignment(unittest.TestCase):
    """界面内容必须与 PRD 10.2 的线框图对得上，不许自造。"""

    def test_工作台含PRD关键字段(self):
        html = page("workbench.html")
        for token in ("FG-20261114-000123", "R-CR-013 v3.2.0", "820,000",
                      "615,000", "25.4%", "DOC-SYS-2025-0031", "CHK-014"):
            self.assertIn(token, html, "工作台缺 PRD 关键字段 %s" % token)

    def test_覆盖度三类计数与PRD一致(self):
        html = page("workbench.html")
        for token in ("已判定", "不适用", "未判定", ">41<", ">9<", ">2<"):
            self.assertIn(token, html)

    def test_裁决面板三选项齐全(self):
        html = page("adjudication.html")
        for token in ("取值 A", "取值 B", "重新抽取", "必填"):
            self.assertIn(token, html)

    def test_预警池含提前量与四档处置(self):
        html = page("alerts.html")
        for token in ("AL-20261112-0031", "R-POST-007 v2.1.0", "62 天",
                      "关闭", "跟进", "上调关注", "触发现场检查"):
            self.assertIn(token, html)

    def test_回放含六层与三个闸门(self):
        html = page("replay.html")
        for token in ("L1", "L2", "L3", "L4", "L5", "L6",
                      "GATE-A", "GATE-B", "六层齐备性检查"):
            self.assertIn(token, html)


class TestReviewGaps75(unittest.TestCase):
    """切片 7.5 评审补充断言（R-F1—R-F11，先红后绿）。"""

    def setUp(self):
        self.css = read(os.path.join(WEB, "assets", "app.css"))
        self.js = read(os.path.join(WEB, "assets", "app.js"))

    # --- R-F1 离线硬约束 ---
    def test_样式与页面不引用任何外网资源(self):
        self.assertNotIn("@import", self.css)
        self.assertNotIn("http://", self.css)
        self.assertNotIn("https://", self.css)
        for name in PAGES:
            self.assertNotIn("https://", page(name), name)

    # --- R-F2 采纳动作 ---
    def test_工作台含PRD三枚操作按钮(self):
        html = page("workbench.html")
        for token in ("采纳", "改写并留痕", "驳回并要求补件"):
            self.assertIn(token, html, "缺 PRD 10.2.1 操作 %s" % token)
        self.assertIn("adopt", self.js, "app.js 未处理采纳动作")

    # --- R-F3 签核按登录岗位校验 ---
    def test_签核按钮按当前岗位校验(self):
        """岗位与闸门归属现在由**服务端会话**下发（PRD 9.4 权限矩阵）。

        要点没变：签核按钮的资格随当前登录岗位变化、无资格时必须说清
        「职责分离」，而且拿不到会话时**默认禁用**（fail-closed）。
        """
        self.assertIn("sign_gates", self.js, "资格判定须用服务端下发的可签核闸门")
        self.assertIn("职责分离", self.js, "无资格签核必须给出职责分离理由")
        self.assertIn("applyGateQualification", self.js, "资格指示须随登录岗位刷新")
        self.assertIn("signs[i].disabled = !ok", self.js, "无资格必须禁用签核按钮")
        for token in ("sign", "data-gate"):
            self.assertIn(token, self.js)

    # --- R-F4 裁决提交可用 ---
    def test_裁决提交按钮会触发表单提交(self):
        html = page("adjudication.html")
        self.assertIn('data-action="adjudicate"', html)
        block = html[html.index('data-action="adjudicate"') - 80:html.index('data-action="adjudicate"')]
        self.assertIn('type="submit"', block)

    # --- R-F5 导出有反馈 ---
    def test_导出按钮有处理逻辑(self):
        self.assertIn("export", self.js, "app.js 未处理导出动作")

    # --- R-F6 回放页案件与卷宗状态自洽 ---
    def test_回放页使用已归档案件(self):
        html = page("replay.html")
        self.assertIn("FG-20260918-000019", html)
        self.assertNotIn("待回写", html)
        self.assertIn("S9", html, "缺 PRD 10.2.4 的贷后段节点")

    # --- R-F7 1440 布局无空列 ---
    def test_宽屏不预留空右栏(self):
        self.assertNotIn("320px", self.css)

    # --- R-F8 时间轴键盘可达 ---
    def test_时间轴节点均可键盘操作(self):
        html = page("replay.html")
        nodes = re.findall(r'<div class="tl-node[^"]*"[^>]*>', html)
        self.assertTrue(nodes)
        for tag in nodes:
            self.assertIn('tabindex="0"', tag)
        self.assertIn("keydown", self.js)

    # --- R-F9 错误提示可被读屏 ---
    def test_表单错误有alert角色(self):
        for name, frag in (("login.html", 'id="login-err"'),
                           ("adjudication.html", 'class="err"')):
            html = page(name)
            i = html.index(frag)
            self.assertIn('role="alert"', html[max(0, i - 60):i + 40], name)

    # --- R-F10 琥珀文字对比度 ---
    def test_警示文字用加深的琥珀色(self):
        self.assertIn("--color-accent-text", self.css)
        block = self.css[self.css.index(".badge-warning"):]
        block = block[:block.index("}")]
        self.assertIn("var(--color-accent-text)", block)

    # --- R-F11 意见不引用未判定规则 ---
    def test_意见卡不引用须人工判定的规则(self):
        html = page("workbench.html")
        self.assertNotIn("R-CR-021 v", html, "未判定规则不得出现版本号意见")

    # --- R-F12 退出真的退出（切片 9.3-b 起：撤销的是**服务端会话**） ---
    def test_退出撤销服务端会话(self):
        """退出必须让会话**真的失效**，而不是只清一个本地键。

        切片 9.3-b 之前本地键就是登录态（服务端不认），
        现在登录态在服务端，退出必须打 `DELETE /api/session`——
        否则关掉页面再回来还能继续用同一个会话。
        """
        self.assertIn('"/api/session"', self.js)
        self.assertIn('method: "DELETE"', self.js)
        self.assertIn("credentials", self.js)


class TestPrdLoginAlignment(unittest.TestCase):
    """评审 A1：PRD 10.2.5 登录线框与实现必须共存且口径一致。

    这条断言防的是「文档层缺口静默重开」——实现先跑、PRD 落后，
    正是切片 7.5 评审时发现的缺口形态。
    """

    def setUp(self):
        self.prd = read(os.path.join(
            ROOT, "PRD-信贷内控合规审查与贷后风险Agent平台.md"))
        self.html = page("login.html")

    def test_PRD含登录线框与认证入口原则(self):
        self.assertIn("### 10.2.5 登录页（认证入口与岗位权限可见）", self.prd)
        self.assertIn("**认证入口与岗位权限可见**", self.prd)

    def test_线框岗位与页面一致(self):
        section = self.prd[self.prd.index("### 10.2.5"):]
        for token in ("内控合规审查岗", "风险研判岗", "贷后管理岗", "内审稽核岗",
                      "GATE-A", "GATE-B", "GATE-C", "只读"):
            self.assertIn(token, section, "PRD 线框缺 %s" % token)
            self.assertIn(token, self.html, "登录页缺 %s" % token)

    def test_演示声明与代签提示两端都在(self):
        for token in ("合成数据", "无法代签", "设备指纹"):
            self.assertIn(token, self.html)
        section = self.prd[self.prd.index("### 10.2.5"):]
        for token in ("合成数据", "无法代签", "设备指纹"):
            self.assertIn(token, section)


class TestIdentityIsServerSide(unittest.TestCase):
    """评审意见 A5：登录与岗位资格**必须由服务端说了算**。

    此前登录页只把账号写进 localStorage 就跳走，页内还有一张
    「账号 → 岗位」对照表——敲个 u-001 就是内控合规审查岗。
    这三条断言把那两条演示路径**钉死**。
    """

    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with io.open(os.path.join(root, "web", "login.html"), encoding="utf-8") as fh:
            cls.login = fh.read()
        with io.open(os.path.join(root, "web", "assets", "app.js"), encoding="utf-8") as fh:
            cls.appjs = fh.read()

    def test_登录页调用真实登录接口(self):
        self.assertIn('fetch("/api/session"', self.login)
        self.assertIn('"POST"', self.login)

    def test_登录页不再用localStorage冒充登录态(self):
        self.assertNotIn('localStorage.setItem("fg.account"', self.login)
        self.assertNotIn("fg.role", self.login)

    def test_前端不再有账号到岗位的本地对照表(self):
        """岗位映射只能在服务端（PRD 9.4 权限矩阵）出现。"""
        self.assertNotIn('"u-001"', self.appjs)
        self.assertNotIn('"u-004"', self.appjs)
        self.assertNotIn("var SCOPE", self.appjs)

    def test_前端身份来自服务端会话(self):
        self.assertIn("fetchSession", self.appjs)
        self.assertIn('"/api/session"', self.appjs)
        self.assertIn("sign_gates", self.appjs)

    def test_拿不到会话时签核按钮默认禁用(self):
        """fail-closed：会话没回来之前，签核按钮就是不可点的。"""
        self.assertIn("applyGateQualification(null)", self.appjs)
        self.assertIn("signs[i].disabled = !ok", self.appjs)


class TestRealDataWiring(unittest.TestCase):
    """切片 9.8：界面数据**来自只读 API**，不是写死的演示行。"""

    @classmethod
    def setUpClass(cls):
        cls.root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with io.open(os.path.join(cls.root, "web", "index.html"), encoding="utf-8") as fh:
            cls.index = fh.read()
        with io.open(os.path.join(cls.root, "web", "workbench.html"), encoding="utf-8") as fh:
            cls.workbench = fh.read()
        with io.open(os.path.join(cls.root, "web", "assets", "app.js"), encoding="utf-8") as fh:
            cls.appjs = fh.read()

    def test_案件列表页声明页面并留出渲染容器(self):
        self.assertIn('data-page="cases"', self.index)
        self.assertIn('id="case-rows"', self.index)
        self.assertIn('id="case-empty"', self.index)

    def test_列表里没有写死的演示数据行(self):
        """真实数据由 API 渲染；写死的行会让人分不清哪行是真的。"""
        body = self.index.split('<tbody id="case-rows">')[1].split("</tbody>")[0]
        self.assertNotIn("<tr>", body, "列表容器里仍有写死的数据行")

    def test_空态指路而不是空白(self):
        self.assertIn("demo_sign_flow.py", self.index)

    def test_前端从只读API取数且带会话(self):
        self.assertIn('FG.get("/api/cases")', self.appjs)
        self.assertIn('FG.get("/api/session")', self.appjs)
        self.assertIn('credentials: "same-origin"', self.appjs)

    def test_工作台读真实案件与签核留痕(self):
        self.assertIn('data-page="workbench"', self.workbench)
        self.assertIn('id="wb-real"', self.workbench)
        self.assertIn("/signatures", self.appjs)

    def test_拿不到会话就跳登录页(self):
        self.assertIn('window.location.href = "login.html"', self.appjs)

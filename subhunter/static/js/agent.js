/* subhunter V5.1 AI-Native 消费顾问与 Copilot 抽屉引擎（SSE 实时时间线 + 纯 DOM 安全 Markdown） */

(() => {
    const WRITE_TOOLS = new Set([
        "set_budget",
        "reclassify_merchant",
        "record_spending_goal",
        "decide",
        "record_interrogation",
        "resolve_decision",
        "run_audit",
    ]);

    const SLASH_SKILLS = [
        { cmd: "/monthly_review", title: "月度消费体检", prompt: "/monthly_review 请对当前月份做一份全维度消费体检（结构、环比、预算、异动与最多 3 条建议）" },
        { cmd: "/budget_coach", title: "预算规划建议", prompt: "/budget_coach 请基于近 3 个月消费基线为我生成保守档和平衡档月度预算方案" },
        { cmd: "/anomaly_explain", title: "异常消费排查", prompt: "/anomaly_explain 请排查并逐条核对本月的消费异动与显著环比上涨项" },
        { cmd: "/export_guide", title: "账单导出与退款帮助", prompt: "/export_guide 请告诉我支付宝和微信如何导出账单，以及遇到重复扣款如何申请退款" },
    ];

    // ===== 纯 DOM 安全 Markdown 渲染器（纯 createElement + textContent，防 XSS）=====
    function appendInlineNodes(parent, text) {
        const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`|\[来源:\s*[^\]]+\])/g;
        let last = 0;
        let match;
        while ((match = tokenRe.exec(text)) !== null) {
            if (match.index > last) {
                parent.appendChild(document.createTextNode(text.slice(last, match.index)));
            }
            const tok = match[0];
            if (tok.startsWith("**") && tok.endsWith("**")) {
                const strong = document.createElement("strong");
                strong.textContent = tok.slice(2, -2);
                parent.appendChild(strong);
            } else if (tok.startsWith("`") && tok.endsWith("`")) {
                const code = document.createElement("code");
                code.textContent = tok.slice(1, -1);
                parent.appendChild(code);
            } else {
                const badge = document.createElement("span");
                badge.className = "md-citation";
                badge.textContent = tok;
                parent.appendChild(badge);
            }
            last = match.index + tok.length;
        }
        if (last < text.length) {
            parent.appendChild(document.createTextNode(text.slice(last)));
        }
    }

    function renderSafeMarkdown(text) {
        const root = document.createElement("div");
        root.className = "md-body";
        let listEl = null;
        let listTag = "";
        const flushList = () => { listEl = null; listTag = ""; };

        for (const rawLine of String(text || "").split(/\r?\n/)) {
            const line = rawLine.trim();
            if (!line) { flushList(); continue; }
            const headMatch = /^(#{1,4})\s+(.+)$/.exec(line);
            if (headMatch) {
                flushList();
                const h = document.createElement(headMatch[1].length <= 2 ? "h3" : "h4");
                appendInlineNodes(h, headMatch[2]);
                root.appendChild(h);
                continue;
            }
            const ulMatch = /^[-*•]\s+(.+)$/.exec(line);
            const olMatch = /^\d+\.\s+(.+)$/.exec(line);
            if (ulMatch || olMatch) {
                const tag = ulMatch ? "ul" : "ol";
                if (!listEl || listTag !== tag) {
                    listEl = document.createElement(tag);
                    listTag = tag;
                    root.appendChild(listEl);
                }
                const li = document.createElement("li");
                appendInlineNodes(li, (ulMatch || olMatch)[1]);
                listEl.appendChild(li);
                continue;
            }
            flushList();
            const p = document.createElement("p");
            appendInlineNodes(p, line);
            root.appendChild(p);
        }
        return root;
    }

    function buildEvidencePanel(rows) {
        if (!Array.isArray(rows) || !rows.length) return null;
        const details = document.createElement("details");
        details.className = "evidence-fold";
        const summary = document.createElement("summary");
        summary.textContent = `查看相关账单（${rows.length} 笔）`;
        details.appendChild(summary);

        const table = document.createElement("table");
        table.className = "evidence-table";
        const thead = document.createElement("thead");
        const headRow = document.createElement("tr");
        for (const h of ["日期", "商户", "分类", "金额"]) {
            const th = document.createElement("th");
            th.textContent = h;
            headRow.appendChild(th);
        }
        thead.appendChild(headRow);
        table.appendChild(thead);

        const tbody = document.createElement("tbody");
        for (const row of rows) {
            const tr = document.createElement("tr");
            const tdDate = document.createElement("td");
            tdDate.textContent = row.date || "";
            const tdMerchant = document.createElement("td");
            const link = document.createElement("a");
            link.href = `/transactions?merchant=${encodeURIComponent(row.merchant || "")}`;
            link.textContent = row.merchant || "未知商户";
            tdMerchant.appendChild(link);
            const tdCat = document.createElement("td");
            tdCat.textContent = row.category_label || row.category || "";
            const tdAmt = document.createElement("td");
            tdAmt.className = "detail-amount";
            tdAmt.textContent = `¥${row.amount_yuan || "0.00"}`;
            tr.append(tdDate, tdMerchant, tdCat, tdAmt);
            tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        details.appendChild(table);
        return details;
    }

    function mountAgentController(rootEl) {
        if (!rootEl || rootEl.dataset.mounted) return null;
        rootEl.dataset.mounted = "1";

        const log = rootEl.querySelector("[data-agent-log]");
        const form = rootEl.querySelector("[data-agent-form]");
        const input = rootEl.querySelector("[data-agent-input]");
        const sendBtn = rootEl.querySelector("[data-agent-send]");
        const resetBtn = rootEl.querySelector("[data-agent-reset]");
        const slashMenu = rootEl.querySelector("[data-slash-menu]");
        const convListEl = rootEl.querySelector("[data-conv-list]");
        const contextBar = rootEl.querySelector("[data-context-bar]");
        const csrf = rootEl.dataset.csrf || document.querySelector('meta[name="subhunter-agent-csrf"]')?.content || "";
        const configured = rootEl.dataset.configured !== "false";

        let conversationId = "";
        let pendingAction = null;
        let currentPageContext = {};

        function updateContextBar() {
            if (!contextBar) return;
            const parts = [];
            if (currentPageContext.selected_month) parts.push(`月份：${currentPageContext.selected_month}`);
            if (currentPageContext.focus_category) parts.push(`分类：${currentPageContext.focus_category}`);
            if (currentPageContext.focus_merchant) parts.push(`商户：${currentPageContext.focus_merchant}`);
            if (currentPageContext.focus_anomaly) parts.push(`异动：${currentPageContext.focus_anomaly}`);
            if (!parts.length) {
                contextBar.hidden = true;
                contextBar.replaceChildren();
                return;
            }
            contextBar.replaceChildren();
            const span = document.createElement("span");
            span.textContent = `正在查看：${parts.join(" · ")}`;
            const clearBtn = document.createElement("button");
            clearBtn.type = "button";
            clearBtn.className = "btn btn-sm";
            clearBtn.textContent = "清除";
            clearBtn.addEventListener("click", () => { currentPageContext = {}; updateContextBar(); });
            contextBar.append(span, clearBtn);
            contextBar.hidden = false;
        }

        function appendBubble(kind, text) {
            const box = document.createElement("div");
            box.className = `agent-msg ${kind}`;
            if (kind === "assistant") {
                box.appendChild(renderSafeMarkdown(text));
            } else {
                const body = document.createElement("div");
                body.textContent = text;
                box.appendChild(body);
            }
            log.appendChild(box);
            box.scrollIntoView({ block: "end" });
            return box;
        }

        function createLiveTurnBox() {
            const box = document.createElement("div");
            box.className = "agent-msg assistant";
            const timeline = document.createElement("details");
            timeline.className = "agent-timeline";
            timeline.open = true;
            const summary = document.createElement("summary");
            summary.textContent = "⏳ 正在分析问题…";
            const list = document.createElement("ul");
            list.className = "agent-timeline-list";
            timeline.append(summary, list);
            box.appendChild(timeline);
            const contentSlot = document.createElement("div");
            box.appendChild(contentSlot);
            log.appendChild(box);
            box.scrollIntoView({ block: "end" });

            const itemsById = new Map();
            const evidenceRows = [];
            let stepCount = 0;

            return {
                box,
                timeline,
                summary,
                contentSlot,
                onToolStart(ev) {
                    stepCount += 1;
                    summary.textContent = `⏳ 正在执行：${ev.label || ev.name}…`;
                    const li = document.createElement("li");
                    li.className = "agent-timeline-item";
                    li.textContent = `⏳ ${ev.label || ev.name}`;
                    list.appendChild(li);
                    itemsById.set(ev.id || String(stepCount), li);
                    box.scrollIntoView({ block: "end" });
                },
                onToolEnd(step) {
                    const key = step.id || String(stepCount);
                    let li = itemsById.get(key);
                    if (!li) {
                        li = document.createElement("li");
                        list.appendChild(li);
                    }
                    li.className = `agent-timeline-item ${step.ok ? "ok" : "err"}`;
                    const ms = typeof step.duration_ms === "number" ? ` · ${step.duration_ms}ms` : "";
                    li.textContent = `${step.ok ? "✓" : "✗"} ${step.label || step.name}${ms}${step.ok ? "" : `（${step.error || "失败"}）`}`;
                    if (Array.isArray(step.evidence_preview)) {
                        for (const row of step.evidence_preview) {
                            if (evidenceRows.length < 12) evidenceRows.push(row);
                        }
                    }
                },
                finishReply(replyText) {
                    if (stepCount > 0) {
                        summary.textContent = `已查看 ${stepCount} 项账单数据`;
                        timeline.open = false;
                    } else {
                        timeline.remove();
                    }
                    contentSlot.replaceChildren(renderSafeMarkdown(replyText));
                    const evPanel = buildEvidencePanel(evidenceRows);
                    if (evPanel) box.appendChild(evPanel);
                    box.scrollIntoView({ block: "end" });
                },
                finishError(errText) {
                    box.className = "agent-msg error";
                    if (stepCount > 0) {
                        summary.textContent = `处理中断（已查看 ${stepCount} 项）`;
                        timeline.open = false;
                    } else {
                        timeline.remove();
                    }
                    const p = document.createElement("div");
                    p.textContent = errText;
                    contentSlot.replaceChildren(p);
                    box.scrollIntoView({ block: "end" });
                },
                finishPending(item) {
                    pendingAction = item;
                    if (stepCount > 0) {
                        summary.textContent = `已查看 ${stepCount} 项账单数据，请确认以下修改`;
                        timeline.open = false;
                    } else {
                        timeline.remove();
                    }
                    box.classList.add("agent-pending");
                    contentSlot.replaceChildren();
                    const preview = item.preview || {};

                    const title = document.createElement("div");
                    title.className = "hitl-title";
                    title.textContent = `待确认操作：${preview.title || item.label}`;
                    contentSlot.appendChild(title);

                    if (Array.isArray(preview.changes) && preview.changes.length) {
                        const table = document.createElement("table");
                        table.className = "hitl-diff-table";
                        const thead = document.createElement("thead");
                        const hr = document.createElement("tr");
                        for (const col of ["变更项", "变更前", "变更后"]) {
                            const th = document.createElement("th");
                            th.textContent = col;
                            hr.appendChild(th);
                        }
                        thead.appendChild(hr);
                        table.appendChild(thead);
                        const tbody = document.createElement("tbody");
                        for (const ch of preview.changes) {
                            const tr = document.createElement("tr");
                            for (const val of [ch.field, ch.before, ch.after]) {
                                const td = document.createElement("td");
                                td.textContent = String(val ?? "");
                                tr.appendChild(td);
                            }
                            tbody.appendChild(tr);
                        }
                        table.appendChild(tbody);
                        contentSlot.appendChild(table);
                    }

                    if (preview.impact) {
                        const impact = document.createElement("div");
                        impact.className = "hitl-impact";
                        impact.textContent = preview.impact;
                        contentSlot.appendChild(impact);
                    }

                    const rawDetails = document.createElement("details");
                    rawDetails.className = "hitl-raw-details";
                    const rawSummary = document.createElement("summary");
                    rawSummary.textContent = "查看详细参数";
                    const pre = document.createElement("pre");
                    pre.textContent = JSON.stringify(item.args || {}, null, 2);
                    rawDetails.append(rawSummary, pre);
                    contentSlot.appendChild(rawDetails);

                    const actions = document.createElement("div");
                    actions.className = "agent-pending-actions";
                    for (const [label, approved] of [["确认写入", true], ["取消", false]]) {
                        const btn = document.createElement("button");
                        btn.type = "button";
                        btn.className = approved ? "btn btn-primary btn-sm" : "btn btn-sm";
                        btn.textContent = label;
                        btn.addEventListener("click", () => {
                            streamRequest("/api/agent/confirm/stream", { pending_id: item.id, approved }, actions, approved);
                        });
                        actions.appendChild(btn);
                    }
                    contentSlot.appendChild(actions);
                    box.scrollIntoView({ block: "end" });
                },
            };
        }

        async function refreshConversationsList() {
            if (!convListEl) return;
            try {
                const resp = await fetch("/api/agent/conversations");
                if (!resp.ok) return;
                const data = await resp.json();
                convListEl.replaceChildren();
                const list = data.conversations || [];
                if (!list.length) {
                    const empty = document.createElement("div");
                    empty.className = "text-faint";
                    empty.style.fontSize = "12px";
                    empty.textContent = "暂无历史会话";
                    convListEl.appendChild(empty);
                    return;
                }
                for (const item of list) {
                    const row = document.createElement("div");
                    row.className = `agent-conv-item${item.conversation_id === conversationId ? " active" : ""}`;
                    const title = document.createElement("span");
                    title.className = "agent-conv-title";
                    title.textContent = item.title || "未命名对话";
                    title.addEventListener("click", () => loadConversation(item.conversation_id));
                    const delBtn = document.createElement("button");
                    delBtn.type = "button";
                    delBtn.className = "btn-danger-ghost";
                    delBtn.textContent = "×";
                    delBtn.title = "删除会话";
                    delBtn.addEventListener("click", async e => {
                        e.stopPropagation();
                        await fetch(`/api/agent/conversations/${encodeURIComponent(item.conversation_id)}`, {
                            method: "DELETE",
                            headers: { "X-Requested-With": "XMLHttpRequest" },
                        });
                        if (item.conversation_id === conversationId) resetConversation();
                        refreshConversationsList();
                    });
                    row.append(title, delBtn);
                    convListEl.appendChild(row);
                }
            } catch (_) { /* ignore */ }
        }

        async function loadConversation(cid) {
            try {
                const resp = await fetch(`/api/agent/conversations/${encodeURIComponent(cid)}`);
                if (!resp.ok) return;
                const data = await resp.json();
                conversationId = data.conversation_id;
                pendingAction = null;
                log.replaceChildren();
                for (const m of data.messages || []) {
                    appendBubble(m.role === "user" ? "user" : "assistant", m.content);
                }
                if (data.pending) {
                    const turn = createLiveTurnBox();
                    turn.finishPending(data.pending);
                }
                if (input && sendBtn) input.disabled = sendBtn.disabled = !!pendingAction;
                refreshConversationsList();
            } catch (_) { /* ignore */ }
        }

        async function streamRequest(path, payload, actionsEl = null, wasApprovedWrite = false) {
            if (!configured) {
                appendBubble("error", "尚未配置模型，请先前往「设置」保存端点、主模型与 API Key。");
                return;
            }
            if (sendBtn) sendBtn.disabled = true;
            if (resetBtn) resetBtn.disabled = true;
            if (actionsEl) {
                for (const b of actionsEl.children) b.disabled = true;
            }
            const turn = createLiveTurnBox();
            try {
                const body = { ...payload, conversation_id: conversationId };
                if (Object.keys(currentPageContext).length && path === "/api/agent/stream") {
                    body.page_context = currentPageContext;
                }
                const resp = await fetch(path, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "X-Requested-With": "XMLHttpRequest",
                        "X-Subhunter-CSRF": csrf,
                    },
                    body: JSON.stringify(body),
                });
                if (!resp.ok) {
                    let errMsg = `请求失败 (${resp.status})`;
                    try {
                        const errData = await resp.json();
                        if (errData.conversation_id) conversationId = errData.conversation_id;
                        if (errData.error) errMsg = errData.error;
                    } catch (_) { /* ignore */ }
                    if (resp.status === 404) conversationId = "";
                    if (actionsEl && [404, 409, 502].includes(resp.status)) {
                        actionsEl.remove();
                        pendingAction = null;
                    }
                    turn.finishError(errMsg);
                    return;
                }
                if (actionsEl) {
                    actionsEl.remove();
                    pendingAction = null;
                }
                const reader = resp.body.getReader();
                const decoder = new TextDecoder();
                let buffer = "";
                let completed = false;
                let hadSuccessfulWrite = false;
                for (;;) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buffer += decoder.decode(value, { stream: true });
                    let idx;
                    while ((idx = buffer.indexOf("\n\n")) >= 0) {
                        const frame = buffer.slice(0, idx);
                        buffer = buffer.slice(idx + 2);
                        let ev = "message";
                        const dataLines = [];
                        for (const line of frame.split("\n")) {
                            if (line.startsWith("event:")) ev = line.slice(6).trim();
                            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
                        }
                        if (!dataLines.length) continue;
                        const data = JSON.parse(dataLines.join("\n"));
                        if (data.conversation_id) conversationId = data.conversation_id;
                        if (ev === "tool_start") {
                            turn.onToolStart(data);
                        } else if (ev === "tool_end") {
                            turn.onToolEnd(data);
                            if (data.ok && (WRITE_TOOLS.has(data.name) || (path === "/api/agent/confirm/stream" && wasApprovedWrite))) {
                                hadSuccessfulWrite = true;
                            }
                        } else if (ev === "confirmation_required") {
                            completed = true;
                            turn.finishPending(data.pending);
                        } else if (ev === "reply") {
                            completed = true;
                            turn.finishReply(data.reply || "");
                        } else if (ev === "error") {
                            completed = true;
                            turn.finishError(data.error || "处理失败");
                        }
                    }
                }
                if (hadSuccessfulWrite) {
                    window.dispatchEvent(new CustomEvent("subhunter:data-changed"));
                    window.showToast?.("已保存并更新数据", "ok");
                }
                if (!completed) turn.finishError("连接提前中断，请重试。");
                refreshConversationsList();
            } catch (err) {
                turn.finishError(`网络错误：${err.message}`);
            } finally {
                if (resetBtn) resetBtn.disabled = false;
                if (input && sendBtn) {
                    input.disabled = sendBtn.disabled = !!pendingAction;
                    if (!pendingAction) input.focus();
                }
            }
        }

        function ask(text) {
            const clean = String(text || "").trim();
            if (!clean || (sendBtn && sendBtn.disabled)) return;
            appendBubble("user", clean);
            streamRequest("/api/agent/stream", { message: clean });
        }

        function resetConversation() {
            pendingAction = null;
            conversationId = "";
            log.replaceChildren();
            if (input && sendBtn) {
                input.disabled = sendBtn.disabled = false;
                input.focus();
            }
            refreshConversationsList();
        }

        if (form && input) {
            form.addEventListener("submit", e => {
                e.preventDefault();
                const text = input.value.trim();
                if (!text || sendBtn?.disabled) return;
                input.value = "";
                if (slashMenu) slashMenu.hidden = true;
                ask(text);
            });
            input.addEventListener("keydown", e => {
                if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    form.requestSubmit();
                }
            });
            // /slash 快捷指令补全菜单
            if (slashMenu) {
                input.addEventListener("input", () => {
                    const val = input.value.trim();
                    if (!val.startsWith("/")) { slashMenu.hidden = true; return; }
                    const matches = SLASH_SKILLS.filter(s => s.cmd.startsWith(val) || val === "/");
                    if (!matches.length) { slashMenu.hidden = true; return; }
                    slashMenu.replaceChildren();
                    for (const s of matches) {
                        const btn = document.createElement("button");
                        btn.type = "button";
                        btn.className = "slash-item";
                        const left = document.createElement("strong");
                        left.textContent = s.cmd;
                        const right = document.createElement("span");
                        right.className = "text-muted";
                        right.textContent = s.title;
                        btn.append(left, right);
                        btn.addEventListener("click", () => {
                            input.value = s.prompt;
                            slashMenu.hidden = true;
                            input.focus();
                        });
                        slashMenu.appendChild(btn);
                    }
                    slashMenu.hidden = false;
                });
            }
        }

        for (const pill of rootEl.querySelectorAll("[data-skill-prompt]")) {
            pill.addEventListener("click", () => ask(pill.dataset.skillPrompt));
        }
        if (resetBtn) resetBtn.addEventListener("click", resetConversation);

        refreshConversationsList();
        return {
            ask,
            setContext(ctx) { currentPageContext = ctx || {}; updateContextBar(); },
            setInput(text) { if (input) { input.value = text; input.focus(); } },
            resetConversation,
        };
    }

    // 挂载独立 /agent 页
    const fullPageRoot = document.getElementById("agent-workspace");
    if (fullPageRoot) mountAgentController(fullPageRoot);

    // 挂载全局右侧可折叠 Copilot 抽屉
    const drawer = document.getElementById("copilot-drawer");
    const drawerCtrl = drawer ? mountAgentController(drawer) : null;

    function detectDefaultPageContext() {
        const ctx = {};
        const dashMonth = document.getElementById("spending-month-selector")?.value;
        const txnMonth = document.getElementById("txns-month-filter")?.value;
        const urlMonth = new URLSearchParams(location.search).get("month");
        const month = dashMonth || txnMonth || urlMonth || "";
        if (/^\d{4}-(0[1-9]|1[0-2])$/.test(month)) ctx.selected_month = month;
        return ctx;
    }

    window.openCopilot = function openCopilot(options = {}) {
        if (!drawer || !drawerCtrl) {
            location.href = "/agent";
            return;
        }
        drawer.classList.add("open");
        drawer.setAttribute("aria-hidden", "false");
        const mergedContext = { ...detectDefaultPageContext(), ...(options.pageContext || {}) };
        if (Object.keys(mergedContext).length) drawerCtrl.setContext(mergedContext);
        if (options.prompt) {
            if (options.autoSend) drawerCtrl.ask(options.prompt);
            else drawerCtrl.setInput(options.prompt);
        }
    };

    window.closeCopilot = function closeCopilot() {
        if (!drawer) return;
        drawer.classList.remove("open");
        drawer.setAttribute("aria-hidden", "true");
    };
})();

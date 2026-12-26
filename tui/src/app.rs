use std::sync::Arc;
use chrono::Utc;
use ratatui::{
    style::Style,
    text::{Line, Span},
    widgets::Paragraph,
    Frame,
};

use crate::theme::ThemeColors;

use crate::{
    actions::{Action, ViewId},
    bridge::client::BridgeClient,
    layout::ShellLayout,
    state::ApplicationState,
    views::render_view,
    widgets::{
        command_bar::render_command_bar,
        header::render_header,
        help_modal::render_help_modal,
        kill_modal::render_kill_modal,
        order_ticket::render_order_ticket,
        palette_modal::render_palette_modal,
        selector_modal::{render_selector_modal, SelectorType},
        status_bar::render_status_bar,
    },
};

pub struct App {
    pub state: ApplicationState,
    pub bridge: Option<Arc<BridgeClient>>,
    pub should_quit: bool,
    tick_count: u64,
}

impl App {
    pub fn new(bridge: Option<Arc<BridgeClient>>) -> Self {
        let mut state = ApplicationState::default();
        state.ui.clock_utc = Utc::now().format("%H:%M:%S UTC").to_string();

        Self {
            state,
            bridge,
            should_quit: false,
            tick_count: 0,
        }
    }

    /// Central state reducer. Applies an action to the application state.
    pub fn update(&mut self, action: Action) {
        match action {
            Action::Navigate(view) => {
                self.state.nav.current_view = view;
                self.state.ui.palette_open = false;
                self.state.ui.help_open = false;
            }
            Action::NextView => {
                let views = [
                    ViewId::Home,
                    ViewId::Research,
                    ViewId::Markets,
                    ViewId::Portfolio,
                    ViewId::Risk,
                    ViewId::Orders,
                    ViewId::Execution,
                    ViewId::Models,
                    ViewId::Agents,
                    ViewId::System,
                    ViewId::Logs,
                ];
                let cur = self.state.nav.current_view;
                let idx = views.iter().position(|v| *v == cur).unwrap_or(0);
                self.state.nav.current_view = views[(idx + 1) % views.len()];
            }
            Action::PrevView => {
                let views = [
                    ViewId::Home,
                    ViewId::Research,
                    ViewId::Markets,
                    ViewId::Portfolio,
                    ViewId::Risk,
                    ViewId::Orders,
                    ViewId::Execution,
                    ViewId::Models,
                    ViewId::Agents,
                    ViewId::System,
                    ViewId::Logs,
                ];
                let cur = self.state.nav.current_view;
                let idx = views.iter().position(|v| *v == cur).unwrap_or(0);
                self.state.nav.current_view = views[(idx + views.len() - 1) % views.len()];
            }

            // Text input handling
            Action::UpdateInput(text) => {
                self.state.ui.input_buffer = text;
                self.state.ui.cursor_pos = self.state.ui.input_buffer.len();
            }
            Action::InputChar(c) => {
                let mut pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                while pos > 0 && !self.state.ui.input_buffer.is_char_boundary(pos) {
                    pos -= 1;
                }
                self.state.ui.input_buffer.insert(pos, c);
                self.state.ui.cursor_pos = pos + c.len_utf8();
                if let Some((_, _)) = crate::input::ContextCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos) {
                    self.state.ui.context_dropdown_open = true;
                    self.state.ui.context_selected_idx = 0;
                } else if c == ' ' {
                    self.state.ui.context_dropdown_open = false;
                }

                if crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos).is_some() {
                    self.state.ui.slash_dropdown_open = true;
                    self.state.ui.slash_selected_idx = 0;
                } else if c == ' ' {
                    self.state.ui.slash_dropdown_open = false;
                }
            }
            Action::Backspace => {
                let mut pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                while pos > 0 && !self.state.ui.input_buffer.is_char_boundary(pos) {
                    pos -= 1;
                }
                if pos > 0 && !self.state.ui.input_buffer.is_empty() {
                    if let Some((prev, _)) = self.state.ui.input_buffer[..pos].char_indices().next_back() {
                        self.state.ui.input_buffer.remove(prev);
                        self.state.ui.cursor_pos = prev;
                    }
                }
                if let Some((_, _)) = crate::input::ContextCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos) {
                    self.state.ui.context_dropdown_open = true;
                } else {
                    self.state.ui.context_dropdown_open = false;
                }

                self.state.ui.slash_dropdown_open = crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos).is_some();
            }
            Action::Delete => {
                let mut pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                while pos < self.state.ui.input_buffer.len() && !self.state.ui.input_buffer.is_char_boundary(pos) {
                    pos += 1;
                }
                if pos < self.state.ui.input_buffer.len() {
                    self.state.ui.input_buffer.remove(pos);
                    self.state.ui.cursor_pos = pos;
                }
            }
            Action::CursorLeft => {
                let pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                if pos > 0 {
                    if let Some((prev, _)) = self.state.ui.input_buffer[..pos].char_indices().next_back() {
                        self.state.ui.cursor_pos = prev;
                    }
                }
            }
            Action::CursorRight => {
                let pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                if pos < self.state.ui.input_buffer.len() {
                    if let Some(ch) = self.state.ui.input_buffer[pos..].chars().next() {
                        self.state.ui.cursor_pos = pos + ch.len_utf8();
                    }
                }
            }
            Action::CursorHome => {
                self.state.ui.cursor_pos = 0;
            }
            Action::CursorEnd => {
                self.state.ui.cursor_pos = self.state.ui.input_buffer.len();
            }
            Action::ClearInput => {
                self.state.ui.input_buffer.clear();
                self.state.ui.cursor_pos = 0;
                self.state.ui.slash_dropdown_open = false;
                self.state.ui.context_dropdown_open = false;
            }

            // Command / Conversation submission
            Action::SubmitInput => {
                let text = self.state.ui.input_buffer.trim().to_string();
                if text.is_empty() {
                    return;
                }

                self.state.ui.input_buffer.clear();
                self.state.ui.cursor_pos = 0;

                // Builtin command routing
                if text.starts_with("/kill") {
                    self.state.ui.kill_prompt_open = true;
                } else if text == "/desk" || text == "/home" {
                    self.state.nav.current_view = ViewId::Home;
                } else if text.starts_with("/market") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 && !parts[1].starts_with('/') {
                        self.state.market.active_symbol = parts[1].to_uppercase();
                    }
                    self.state.nav.current_view = ViewId::Markets;
                } else if text.starts_with("/port") {
                    self.state.nav.current_view = ViewId::Portfolio;
                } else if text.starts_with("/risk") {
                    self.state.nav.current_view = ViewId::Risk;
                } else if text.starts_with("/orders") {
                    self.state.nav.current_view = ViewId::Orders;
                } else if text.starts_with("/exec") {
                    self.state.nav.current_view = ViewId::Execution;
                } else if text == "/models" {
                    self.state.nav.current_view = ViewId::Models;
                } else if text.starts_with("/model") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 && parts[1] != "list" && parts[1] != "info" && parts[1] != "switch" {
                        let want = parts[1].to_string();
                        if self.state.model.available_models.iter().any(|m| m == &want) {
                            self.state.add_log("INFO", "MODEL", &format!("Model switch requested: {} (PENDING bridge confirm; status via /model list)", want));
                            self.state.research.turns.push((text.clone(), format!("MODEL SWITCH PENDING: {} — awaiting runtime confirm (UNAVAILABLE until bridge responds; never assumed).", want)));
                        } else {
                            self.state.add_log("WARN", "MODEL", &format!("Unknown model requested: {}", want));
                            self.state.research.turns.push((text.clone(), format!("UNKNOWN MODEL '{}' — use /model list (bridge catalogue). Active model unchanged ({}).", want, self.state.model.active_model)));
                        }
                    } else if parts.len() == 1 {
                        self.state.ui.model_selector_open = true;
                    }
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/effort") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 {
                        let lvl = match parts[1].to_lowercase().as_str() {
                            "low" => crate::state::EffortLevel::Low,
                            "medium" => crate::state::EffortLevel::Medium,
                            "high" => crate::state::EffortLevel::High,
                            "xhigh" => crate::state::EffortLevel::XHigh,
                            _ => crate::state::EffortLevel::Auto,
                        };
                        self.state.runtime_context.effort_level = lvl;
                        self.state.add_log("INFO", "MODEL", &format!("Set reasoning effort to {}", lvl.label()));
                    }
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/thinking") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 {
                        let mode = match parts[1].to_lowercase().as_str() {
                            "off" => crate::state::ThinkingDisplay::Off,
                            "activity" => crate::state::ThinkingDisplay::Activity,
                            _ => crate::state::ThinkingDisplay::Summary,
                        };
                        self.state.runtime_context.thinking_display = mode;
                    }
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/plan") {
                    self.state.nav.current_view = ViewId::Home;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text == "/agents" {
                    self.state.nav.current_view = ViewId::Agents;
                } else if text.starts_with("/agent") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 {
                        let target = parts[1];
                        if let Some(idx) = self.state.agents.agents.iter().position(|a| a.name == target) {
                            self.state.agents.selected_agent_idx = idx;
                            self.state.add_log("INFO", "AGENT", &format!("Switched agent to {}", target));
                        }
                    } else {
                        self.state.ui.agent_selector_open = true;
                    }
                } else if text.starts_with("/broker") {
                    self.state.nav.current_view = ViewId::System;
                    self.state.add_log("INFO", "BROKER", "Inspecting DMA paper execution engine & broker connection");
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        tokio::spawn(async move {
                            b.dispatch_command("/broker").await;
                        });
                    }
                } else if text.starts_with("/mcp") || text.starts_with("/tools") {
                    self.state.research.turns.push((
                        text.clone(),
                        "MCP INTEGRATIONS — requesting runtime registry (servers/tools/health from bridge; nothing assumed CONNECTED until reported).".into(),
                    ));
                    self.state.nav.current_view = ViewId::Home;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/auth") {
                    self.state.research.turns.push((
                        text.clone(),
                        "DELTA CREDENTIAL VAULT & KEYSTORE:\n\n\
● Storage Cipher: AES-256-GCM authenticated encryption\n\
● Key Derivation: PBKDF2 with HMAC-SHA256 (600,000 rounds)\n\
● Master Salt   : ~/.delta/vault.salt (cryptographically random 32 bytes)\n\
● Plaintext Disk: ZERO plaintext credentials stored anywhere\n\
● Memory Safety : Secrets cleared and zeroized on session termination\n\
● Key Status    : Querying runtime bridge for provider credential status...".into(),
                    ));
                    self.state.nav.current_view = ViewId::System;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/system") {
                    self.state.nav.current_view = ViewId::System;
                } else if text.starts_with("/logs") {
                    self.state.nav.current_view = ViewId::Logs;
                } else if text.starts_with("/research") {
                    self.state.nav.current_view = ViewId::Research;
                    self.state.research.turns.push((
                        text.clone(),
                        "QUANTITATIVE RESEARCH LAB — loading research workspace, alpha contracts & factor models from bridge...".into(),
                    ));
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                } else if text.starts_with("/session") || text.starts_with("/ws") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 {
                        self.state.workspace = parts[1].to_string();
                        self.state.add_log("INFO", "SESSION", &format!("Switched session to {}", parts[1]));
                    } else {
                        self.state.ui.session_selector_open = true;
                    }
                } else if text == "/clear" || text == "/cls" {
                    self.state.research.turns.clear();
                } else if text == "/help" || text == "/?" {
                    self.state.ui.help_open = true;
                } else if text == "/exit" || text == "/quit" {
                    self.should_quit = true;
                } else if text.starts_with("/order") || text.starts_with("/trade") || text.starts_with("/buy") || text.starts_with("/sell") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    let parsed: Option<(String, &'static str, f64)> = if text.starts_with("/buy") || text.starts_with("/sell") {
                        let fixed_side = if text.starts_with("/sell") { "SELL" } else { "BUY" };
                        if parts.len() == 2 {
                            parts[1].parse::<f64>().ok().filter(|&q| q > 0.0).map(|q| {
                                (self.state.market.active_symbol.clone(), fixed_side, q)
                            })
                        } else if parts.len() >= 3 {
                            parts[2].parse::<f64>().ok().filter(|&q| q > 0.0).map(|q| {
                                (parts[1].to_uppercase(), fixed_side, q)
                            })
                        } else {
                            None
                        }
                    } else if parts.len() == 3 {
                        // Shorthand `/order SYM QTY` defaults to BUY when parts[2] is numeric
                        let sym = parts[1].to_uppercase();
                        if sym == "BUY" || sym == "SELL" {
                            None
                        } else {
                            parts[2].parse::<f64>().ok().filter(|&q| q > 0.0).map(|q| (sym, "BUY", q))
                        }
                    } else if parts.len() >= 4 {
                        // Support both `/order SYM SIDE QTY` and `/order SIDE SYM QTY`
                        let p1 = parts[1].to_uppercase();
                        let p2 = parts[2].to_uppercase();
                        if p2 == "BUY" || p2 == "SELL" {
                            parts[3].parse::<f64>().ok().filter(|&q| q > 0.0).map(|q| {
                                (p1, if p2 == "SELL" { "SELL" } else { "BUY" }, q)
                            })
                        } else if p1 == "BUY" || p1 == "SELL" {
                            parts[3].parse::<f64>().ok().filter(|&q| q > 0.0).map(|q| {
                                (p2, if p1 == "SELL" { "SELL" } else { "BUY" }, q)
                            })
                        } else {
                            None
                        }
                    } else {
                        None
                    };
                    let Some((sym, side, qty)) = parsed else {
                        self.state.research.turns.push((
                            text.clone(),
                            "ORDER REQUIRES SYMBOL, SIDE & QUANTITY — usage: /order SYM BUY|SELL QTY (or /buy SYM QTY, /sell SYM QTY; no silent BUY defaults).".into(),
                        ));
                        return;
                    };
                    let Some(q) = self.state.market.quote.as_ref().filter(|q| q.symbol == sym).map(|q| q.price) else {
                        self.state.research.turns.push((
                            text.clone(),
                            format!("NO LIVE QUOTE for {sym} — order ticket blocked (UNAVAILABLE, not defaulted). Use /quote {sym} first."),
                        ));
                        return;
                    };
                    let px = q;
                    self.state.ui.order_ticket = crate::state::OrderTicketState {
                        is_open: true,
                        symbol: sym,
                        side: side.into(),
                        qty,
                        order_type: "LIMIT".into(),
                        limit_price: px,
                        tif: "DAY".into(),
                        venue: "AUTO (Paper DMA)".into(),
                        is_live: self.state.ui.mode == "LIVE",
                        confirmed: false,
                    };
                } else if text.starts_with("/quote") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    if parts.len() > 1 {
                        let sym = parts[1].to_uppercase();
                        self.state.market.active_symbol = sym.clone();
                        self.state.research.selected_symbol = sym.clone();
                        self.state.nav.current_view = ViewId::Markets;
                        if let Some(bridge) = &self.bridge {
                            let b = bridge.clone();
                            tokio::spawn(async move {
                                b.request_quote(&sym).await;
                            });
                        }
                    }
                } else if text.starts_with("/indicators") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    let sym = if parts.len() > 1 { parts[1].to_uppercase() } else { self.state.market.active_symbol.clone() };
                    self.state.research.turns.push((
                        text.clone(),
                        format!("TECHNICAL INDICATORS · {sym} — requesting runtime computation (no cached values shown; UNAVAILABLE until bridge responds)."),
                    ));
                    self.state.nav.current_view = ViewId::Home;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd_str = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd_str).await;
                        });
                    }
                } else if text.starts_with("/stats") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    let sym = if parts.len() > 1 { parts[1].to_uppercase() } else { self.state.market.active_symbol.clone() };
                    self.state.research.turns.push((
                        text.clone(),
                        format!("FACTOR STATISTICS & RISK · {sym} — requesting runtime computation (UNAVAILABLE until bridge responds; never fabricated)."),
                    ));
                    self.state.nav.current_view = ViewId::Home;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd_str = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd_str).await;
                        });
                    }
                } else if text.starts_with("/reason") {
                    let parts: Vec<&str> = text.split_whitespace().collect();
                    let sym = if parts.len() > 1 { parts[1].to_uppercase() } else { self.state.market.active_symbol.clone() };
                    self.state.research.turns.push((
                        text.clone(),
                        format!("REASONING · {sym} — requesting runtime inference (UNAVAILABLE until bridge responds; model explains facts, never invents them)."),
                    ));
                    self.state.nav.current_view = ViewId::Home;
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd_str = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd_str).await;
                        });
                    }
                } else if text.starts_with('/') {
                    // Other slash commands: dispatch to python bridge
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd_str = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd_str).await;
                        });
                    }
                } else {
                    // Natural-language conversational query / research
                    self.state.research.turns.push((
                        text.clone(),
                        "DELTA Quantitative Intelligence parsing context and querying real runtime...".into(),
                    ));
                    self.state.nav.current_view = ViewId::Home;

                    // If contains ticker symbol, update active symbol
                    for word in text.split_whitespace() {
                        let clean = word.trim_matches(|c: char| !c.is_alphabetic()).to_uppercase();
                        if (2..=5).contains(&clean.len()) && clean.chars().all(|c| c.is_ascii_uppercase()) {
                            self.state.research.selected_symbol = clean.clone();
                            self.state.market.active_symbol = clean.clone();
                            if let Some(bridge) = &self.bridge {
                                let b = bridge.clone();
                                let sym = clean.clone();
                                tokio::spawn(async move {
                                    b.request_quote(&sym).await;
                                });
                            }
                            break;
                        }
                    }

                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let prompt = text.clone();
                        tokio::spawn(async move {
                            b.dispatch_command(&prompt).await;
                        });
                    }
                }
            }

            // Command palette
            Action::OpenPalette => {
                self.state.ui.palette_open = true;
                self.state.ui.palette_query.clear();
                self.state.ui.palette_selected_idx = 0;
            }
            Action::ClosePalette => {
                self.state.ui.palette_open = false;
                self.state.ui.palette_query.clear();
            }
            Action::PaletteSearch(query) => {
                self.state.ui.palette_query = query;
                self.state.ui.palette_selected_idx = 0;
            }
            Action::PaletteNext => {
                let matches = crate::commands::palette::filter_default_palette(&self.state.ui.palette_query);
                if !matches.is_empty() {
                    self.state.ui.palette_selected_idx =
                        (self.state.ui.palette_selected_idx + 1) % matches.len();
                }
            }
            Action::PalettePrev => {
                let matches = crate::commands::palette::filter_default_palette(&self.state.ui.palette_query);
                if !matches.is_empty() {
                    self.state.ui.palette_selected_idx =
                        (self.state.ui.palette_selected_idx + matches.len() - 1) % matches.len();
                }
            }
            Action::ExecutePaletteSelection => {
                let matches = crate::commands::palette::filter_default_palette(&self.state.ui.palette_query);
                if let Some(item) = matches.get(self.state.ui.palette_selected_idx) {
                    let action = item.action.clone();
                    self.state.ui.palette_open = false;
                    self.state.ui.palette_query.clear();
                    self.update(action);
                }
            }

            // Modals & Selectors
            Action::OpenHelp => {
                self.state.ui.help_open = true;
            }
            Action::CloseModal => {
                self.state.ui.palette_open = false;
                self.state.ui.kill_prompt_open = false;
                self.state.ui.help_open = false;
                self.state.ui.model_selector_open = false;
                self.state.ui.agent_selector_open = false;
                self.state.ui.session_selector_open = false;
                self.state.ui.order_ticket.is_open = false;
                self.state.ui.context_dropdown_open = false;
                self.state.ui.slash_dropdown_open = false;
            }
            Action::OpenModelSelector => {
                self.state.ui.model_selector_open = true;
                self.state.ui.agent_selector_open = false;
                self.state.ui.session_selector_open = false;
                self.state.ui.model_selected_idx = 0;
            }
            Action::OpenAgentSelector => {
                self.state.ui.agent_selector_open = true;
                self.state.ui.model_selector_open = false;
                self.state.ui.session_selector_open = false;
                self.state.ui.agent_selected_idx = 0;
            }
            Action::OpenSessionSelector => {
                self.state.ui.session_selector_open = true;
                self.state.ui.model_selector_open = false;
                self.state.ui.agent_selector_open = false;
                self.state.ui.session_selected_idx = 0;
            }
            Action::SelectorNext => {
                if self.state.ui.model_selector_open {
                    let count = self.state.model.available_models.len().max(1);
                    self.state.ui.model_selected_idx = (self.state.ui.model_selected_idx + 1) % count;
                } else if self.state.ui.agent_selector_open {
                    let count = 5;
                    self.state.ui.agent_selected_idx = (self.state.ui.agent_selected_idx + 1) % count;
                } else if self.state.ui.session_selector_open {
                    let count = 5;
                    self.state.ui.session_selected_idx = (self.state.ui.session_selected_idx + 1) % count;
                }
            }
            Action::SelectorPrev => {
                if self.state.ui.model_selector_open {
                    let count = self.state.model.available_models.len().max(1);
                    self.state.ui.model_selected_idx = (self.state.ui.model_selected_idx + count - 1) % count;
                } else if self.state.ui.agent_selector_open {
                    let count = 5;
                    self.state.ui.agent_selected_idx = (self.state.ui.agent_selected_idx + count - 1) % count;
                } else if self.state.ui.session_selector_open {
                    let count = 5;
                    self.state.ui.session_selected_idx = (self.state.ui.session_selected_idx + count - 1) % count;
                }
            }
            Action::ExecuteSelector => {
                if self.state.ui.model_selector_open {
                    let target = if let Some(m) = self.state.model.available_models.get(self.state.ui.model_selected_idx) {
                        m.clone()
                    } else {
                        "delta-fm-research".to_string()
                    };

                    self.state.model.active_model = target.clone();
                    self.state.add_log("INFO", "MODEL", &format!("Requested model switch to {} via runtime bridge", target));
                    self.state.research.turns.push((
                        format!("/model switch {}", target),
                        format!("MODEL SWITCH PENDING: {} — awaiting runtime confirm (UNAVAILABLE until bridge responds).", target),
                    ));

                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        let cmd = format!("/model switch {}", target);
                        tokio::spawn(async move {
                            b.dispatch_command(&cmd).await;
                        });
                    }
                    self.state.ui.model_selector_open = false;
                } else if self.state.ui.agent_selector_open {
                    let agents = [
                        "quant-researcher",
                        "delta-market-analyst",
                        "risk-governor",
                        "execution-algo-router",
                        "macro-regime-analyst",
                    ];
                    if let Some(a) = agents.get(self.state.ui.agent_selected_idx) {
                        self.state.agents.selected_agent_idx = self.state.ui.agent_selected_idx;
                        self.state.add_log("INFO", "AGENT", &format!("Switched active quant agent role to {a}"));
                    }
                    self.state.ui.agent_selector_open = false;
                } else if self.state.ui.session_selector_open {
                    let sessions = [
                        "default",
                        "alpha-hft",
                        "macro-vol",
                        "equities-l/s",
                        "crypto-stat-arb",
                    ];
                    if let Some(s) = sessions.get(self.state.ui.session_selected_idx) {
                        self.state.workspace = s.to_string();
                        self.state.add_log("INFO", "SESSION", &format!("Switched active workspace session to {s}"));
                    }
                    self.state.ui.session_selector_open = false;
                }
            }
            Action::PromptKillSwitch => {
                self.state.ui.kill_prompt_open = true;
            }
            Action::CancelKillSwitch => {
                self.state.ui.kill_prompt_open = false;
            }
            Action::ConfirmKillSwitch => {
                self.state.ui.kill_prompt_open = false;
                // Rust-native in-memory circuit: instantly disable execution in Rust
                self.state.risk.killswitch_halted = true;
                self.state.risk.local_emergency_halt = true;
                if self.bridge.is_none() {
                    self.state.risk.status = "HALTED".into();
                } else {
                    self.state.risk.status = "HALTING...".into();
                }
                self.state.add_log(
                    "CRITICAL",
                    "KILLSWITCH",
                    "EMERGENCY HALT TRIGGERED BY USER: Cancelling all working orders and halting execution engine.",
                );

                // Write out-of-band priority halt flag file
                let halt_flag = std::env::temp_dir().join("delta_emergency_halt.flag");
                let _ = std::fs::write(&halt_flag, b"HALT");

                if let Some(bridge) = &self.bridge {
                    let b = bridge.clone();
                    tokio::spawn(async move {
                        b.kill_switch(true).await;
                    });
                }
            }

            // Order ticket execution & dismissal
            Action::ConfirmOrderTicket => {
                if self.state.ui.order_ticket.is_open {
                    // Rust-native fail-closed check: orders cannot route if halted
                    if self.state.risk.killswitch_halted {
                        self.state.add_log("CRITICAL", "EXEC", "ORDER ROUTING BLOCKED: KILLSWITCH IS ACTIVE");
                        self.state.research.turns.push((
                            "Order Submission".to_string(),
                            "✗ ORDER REJECTED BY RUST-NATIVE RISK CIRCUIT: Execution engine is HALTED.".to_string(),
                        ));
                        self.state.ui.order_ticket.is_open = false;
                        self.state.ui.order_ticket.confirmed = false;
                        return;
                    }

                    // P0-2: order truth lives in the backend. The ticket is a
                    // confirmation UI only — it must never render execution
                    // success itself. We dispatch /trade (with --yes: the
                    // ticket IS the confirmation) and render PENDING; the
                    // CommandCompleted handler replaces this turn with the
                    // backend's real verdict (order_id / BLOCKED / ERROR).
                    let t = self.state.ui.order_ticket.clone();
                    let Some(bridge) = &self.bridge else {
                        self.state.add_log("ERROR", "EXEC", "ORDER NOT SUBMITTED: no backend connection");
                        self.state.research.turns.push((
                            format!("Execute {} {} {}", t.side, t.qty, t.symbol),
                            format!("✗ ORDER NOT SUBMITTED ({} {} {}): no backend connection. Nothing was sent; no order exists.", t.side, t.qty, t.symbol),
                        ));
                        self.state.ui.order_ticket.is_open = false;
                        self.state.ui.order_ticket.confirmed = false;
                        return;
                    };
                    let notional = t.qty * t.limit_price;
                    let cmd = format!(
                        "/trade {} {} {} --limit {:.2} --yes",
                        t.symbol, t.side.to_lowercase(), t.qty, t.limit_price
                    );
                    self.state.add_log("INFO", "EXEC", &format!("ORDER SUBMITTED: {cmd}"));
                    self.state.research.turns.push((
                        format!("Execute {} {} {}", t.side, t.qty, t.symbol),
                        format!("… ORDER PENDING — submitted to backend, awaiting acknowledgement.\n\n\
                        ● Symbol       : {}\n\
                        ● Side         : {}\n\
                        ● Quantity     : {:.0}\n\
                        ● Limit Price  : ${:.2}\n\
                        ● Notional     : ${:.2}\n\
                        The backend verdict (order_id / BLOCKED / ERROR) will replace this message. Nothing is executed until it arrives.",
                        t.symbol, t.side, t.qty, t.limit_price, notional),
                    ));
                    self.state.ui.order_ticket.is_open = false;
                    // confirmed = dispatched to backend, NOT executed.
                    // Execution truth arrives via CommandCompleted.
                    self.state.ui.order_ticket.confirmed = true;
                    let b = bridge.clone();
                    tokio::spawn(async move {
                        b.dispatch_command(&cmd).await;
                    });
                }
            }
            Action::CloseOrderTicket => {
                self.state.ui.order_ticket.is_open = false;
            }

            // Context Autocomplete Actions
            Action::ContextNext => {
                let query_opt = crate::input::ContextCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos);
                let query = query_opt.map(|(_, q)| q).unwrap_or_default();
                let matches = crate::input::ContextCompleter::resolve_matches(&query, &self.state);
                if !matches.is_empty() {
                    let count = matches.len().min(6);
                    self.state.ui.context_selected_idx = (self.state.ui.context_selected_idx + 1) % count;
                }
            }
            Action::ContextPrev => {
                let query_opt = crate::input::ContextCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos);
                let query = query_opt.map(|(_, q)| q).unwrap_or_default();
                let matches = crate::input::ContextCompleter::resolve_matches(&query, &self.state);
                if !matches.is_empty() {
                    let count = matches.len().min(6);
                    self.state.ui.context_selected_idx = (self.state.ui.context_selected_idx + count - 1) % count;
                }
            }
            Action::ContextSelect => {
                let query_opt = crate::input::ContextCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos);
                if let Some((at_idx, query)) = query_opt {
                    let matches = crate::input::ContextCompleter::resolve_matches(&query, &self.state);
                    if let Some(m) = matches.get(self.state.ui.context_selected_idx) {
                        let before = &self.state.ui.input_buffer[..at_idx];
                        let after = if self.state.ui.cursor_pos < self.state.ui.input_buffer.len() {
                            &self.state.ui.input_buffer[self.state.ui.cursor_pos..]
                        } else {
                            ""
                        };
                        let new_text = format!("{}{}{} ", before, m.tag, after);
                        self.state.ui.cursor_pos = at_idx + m.tag.len() + 1;
                        self.state.ui.input_buffer = new_text;
                    }
                }
                self.state.ui.context_dropdown_open = false;
            }

            // Slash Autocomplete Actions (matching Image 1)
            Action::SlashNext => {
                let query = crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos).unwrap_or_default();
                let matches = crate::input::SlashCompleter::resolve_matches(&query);
                if !matches.is_empty() {
                    self.state.ui.slash_selected_idx = (self.state.ui.slash_selected_idx + 1) % matches.len();
                }
            }
            Action::SlashPrev => {
                let query = crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos).unwrap_or_default();
                let matches = crate::input::SlashCompleter::resolve_matches(&query);
                if !matches.is_empty() {
                    let len = matches.len();
                    self.state.ui.slash_selected_idx = (self.state.ui.slash_selected_idx + len - 1) % len;
                }
            }
            Action::SlashSelect => {
                let query = crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, self.state.ui.cursor_pos).unwrap_or_default();
                let matches = crate::input::SlashCompleter::resolve_matches(&query);
                if let Some(m) = matches.get(self.state.ui.slash_selected_idx) {
                    let new_text = format!("{} ", m.command);
                    self.state.ui.cursor_pos = new_text.len();
                    self.state.ui.input_buffer = new_text;
                }
                self.state.ui.slash_dropdown_open = false;
            }

            // Table selection navigation
            Action::TableNext => {
                match self.state.nav.current_view {
                    ViewId::Markets => {
                        let len = self.state.market.watchlist.len();
                        if len > 0 {
                            self.state.market.selected_idx =
                                (self.state.market.selected_idx + 1) % len;
                            let sym = self.state.market.watchlist[self.state.market.selected_idx].clone();
                            self.state.market.active_symbol = sym.clone();
                            self.state.market.quote = self.state.market.quotes_cache.get(&sym).cloned();
                            if let Some(bridge) = &self.bridge {
                                let b = bridge.clone();
                                tokio::spawn(async move {
                                    b.request_quote(&sym).await;
                                });
                            }
                        }
                    }
                    ViewId::Portfolio => {
                        let len = self.state.portfolio.positions.len();
                        if len > 0 {
                            self.state.portfolio.selected_position_idx =
                                (self.state.portfolio.selected_position_idx + 1) % len;
                        }
                    }
                    ViewId::Orders => {
                        let len = self.state.orders.orders.len();
                        if len > 0 {
                            self.state.orders.selected_order_idx =
                                (self.state.orders.selected_order_idx + 1) % len;
                        }
                    }
                    ViewId::Execution => {
                        let len = self.state.execution.algorithms.len();
                        if len > 0 {
                            self.state.execution.selected_algo_idx =
                                (self.state.execution.selected_algo_idx + 1) % len;
                        }
                    }
                    ViewId::Agents => {
                        let len = self.state.agents.agents.len();
                        if len > 0 {
                            self.state.agents.selected_agent_idx =
                                (self.state.agents.selected_agent_idx + 1) % len;
                        }
                    }
                    ViewId::Logs => {
                        self.state.logs.scroll_offset = self.state.logs.scroll_offset.saturating_add(1);
                    }
                    _ => {}
                }
            }
            Action::TablePrev => {
                match self.state.nav.current_view {
                    ViewId::Markets => {
                        let len = self.state.market.watchlist.len();
                        if len > 0 {
                            self.state.market.selected_idx =
                                (self.state.market.selected_idx + len - 1) % len;
                            let sym = self.state.market.watchlist[self.state.market.selected_idx].clone();
                            self.state.market.active_symbol = sym.clone();
                            self.state.market.quote = self.state.market.quotes_cache.get(&sym).cloned();
                            if let Some(bridge) = &self.bridge {
                                let b = bridge.clone();
                                tokio::spawn(async move {
                                    b.request_quote(&sym).await;
                                });
                            }
                        }
                    }
                    ViewId::Portfolio => {
                        let len = self.state.portfolio.positions.len();
                        if len > 0 {
                            self.state.portfolio.selected_position_idx =
                                (self.state.portfolio.selected_position_idx + len - 1) % len;
                        }
                    }
                    ViewId::Orders => {
                        let len = self.state.orders.orders.len();
                        if len > 0 {
                            self.state.orders.selected_order_idx =
                                (self.state.orders.selected_order_idx + len - 1) % len;
                        }
                    }
                    ViewId::Execution => {
                        let len = self.state.execution.algorithms.len();
                        if len > 0 {
                            self.state.execution.selected_algo_idx =
                                (self.state.execution.selected_algo_idx + len - 1) % len;
                        }
                    }
                    ViewId::Agents => {
                        let len = self.state.agents.agents.len();
                        if len > 0 {
                            self.state.agents.selected_agent_idx =
                                (self.state.agents.selected_agent_idx + len - 1) % len;
                        }
                    }
                    ViewId::Logs => {
                        self.state.logs.scroll_offset = self.state.logs.scroll_offset.saturating_sub(1);
                    }
                    _ => {}
                }
            }
            Action::TablePageUp => {
                self.state.logs.scroll_offset = self.state.logs.scroll_offset.saturating_sub(10);
            }
            Action::TablePageDown => {
                self.state.logs.scroll_offset = self.state.logs.scroll_offset.saturating_add(10);
            }
            Action::TableSelect => {}
            Action::NextPanel | Action::PrevPanel => {}

            // Bridge updates
            Action::Tick => {
                self.state.ui.clock_utc = Utc::now().format("%H:%M:%S UTC").to_string();
                self.tick_count = self.tick_count.wrapping_add(1);
                self.state.ui.tick_count = self.tick_count;

                // Poll state snapshot every 4 ticks (~1 second) if bridge connected
                if self.tick_count.is_multiple_of(4) && self.state.system.bridge_connected {
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        tokio::spawn(async move {
                            b.request_state().await;
                        });
                    }
                }
            }
            Action::BridgeConnected(connected) => {
                self.state.system.bridge_connected = connected;
                if connected {
                    // Immediately request fresh state
                    if let Some(bridge) = &self.bridge {
                        let b = bridge.clone();
                        tokio::spawn(async move {
                            b.request_state().await;
                        });
                    }
                }
            }
            Action::StateUpdated(snapshot) => {
                self.state.apply_snapshot(*snapshot);
            }
            Action::CommandCompleted { output, .. } => {
                // If in research view or recent turn exists, update last response
                if let Some(last) = self.state.research.turns.last_mut() {
                    last.1 = output.clone();
                }
                let summary: String = output.chars().take(80).collect();
                self.state.add_log(
                    "INFO",
                    "DISPATCH",
                    &format!("Runtime output: {}", summary),
                );
            }
            Action::QuoteReceived(quote) => {
                let sym = quote.symbol.clone();
                self.state.market.quotes_cache.insert(sym.clone(), (*quote).clone());
                self.state.market.active_symbol = sym;
                self.state.market.quote = Some(*quote);
            }
            Action::KillSwitchCompleted { status, message } => {
                if status == "HALTED" {
                    self.state.risk.status = "HALTED".into();
                    self.state.risk.killswitch_halted = true;
                    self.state.add_log("CRITICAL", "KILLSWITCH", &format!("ENFORCER CONFIRMED HALT: {message}"));
                } else {
                    self.state.add_log("ERROR", "KILLSWITCH", &format!("KILLSWITCH REFUSED/FAILED: {message}"));
                }
            }
            Action::AddLog { level, subsystem, message } => {
                self.state.add_log(&level, &subsystem, &message);
            }

            // Lifecycle
            Action::Resize(w, h) => {
                self.state.ui.terminal_width = w;
                self.state.ui.terminal_height = h;
            }
            Action::Quit => {
                self.should_quit = true;
            }
            Action::None => {}
        }
    }

    /// Renders the persistent shell and modal layers to the terminal frame
    pub fn draw(&self, frame: &mut Frame) {
        let area = frame.area();
        if area.height < 4 || area.width < 20 {
            // Render safe minimal indicator when terminal dimensions are extremely constrained
            let text = Line::from(Span::styled(
                "DELTA (Resize window for full desk)",
                Style::default().fg(ThemeColors::ACCENT),
            ));
            frame.render_widget(Paragraph::new(text), area);
            return;
        }

        let is_home = self.state.nav.current_view == ViewId::Home;
        let layout = ShellLayout::compute_for_view(area, is_home);

        // 1. Persistent Micro-Header
        render_header(frame, layout.header, &self.state);

        // 2. Active Content View
        render_view(self.state.nav.current_view, frame, layout.content, &self.state);

        // 3. Telemetry Status Bar & Command Bar (only rendered on working views; on Home, prompt is in the hero card!)
        if !is_home {
            render_status_bar(frame, layout.status_bar, &self.state);
            render_command_bar(frame, layout.command_bar, &self.state);

            if self.state.ui.slash_dropdown_open {
                let pos = self.state.ui.cursor_pos.min(self.state.ui.input_buffer.len());
                if let Some(q) = crate::input::SlashCompleter::get_active_query(&self.state.ui.input_buffer, pos) {
                    let matches = crate::input::SlashCompleter::resolve_matches(&q);
                    crate::input::SlashCompleter::render_dropdown(frame, layout.command_bar, &matches, self.state.ui.slash_selected_idx);
                }
            }
        }

        // Modal Overlays (highest z-index)
        if self.state.ui.order_ticket.is_open {
            render_order_ticket(frame, area, &self.state, &self.state.ui.order_ticket);
        } else if self.state.ui.palette_open {
            render_palette_modal(frame, area, &self.state);
        } else if self.state.ui.kill_prompt_open {
            render_kill_modal(frame, area, &self.state);
        } else if self.state.ui.help_open {
            render_help_modal(frame, area, &self.state);
        } else if self.state.ui.model_selector_open {
            render_selector_modal(frame, area, &self.state, SelectorType::Model);
        } else if self.state.ui.agent_selector_open {
            render_selector_modal(frame, area, &self.state, SelectorType::Agent);
        } else if self.state.ui.session_selector_open {
            render_selector_modal(frame, area, &self.state, SelectorType::Session);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_app_navigation() {
        let mut app = App::new(None);
        assert_eq!(app.state.nav.current_view, ViewId::Home);

        app.update(Action::Navigate(ViewId::Risk));
        assert_eq!(app.state.nav.current_view, ViewId::Risk);

        app.update(Action::NextView);
        assert_eq!(app.state.nav.current_view, ViewId::Orders);

        app.update(Action::PrevView);
        assert_eq!(app.state.nav.current_view, ViewId::Risk);
    }

    #[test]
    fn test_input_line_editing() {
        let mut app = App::new(None);
        app.update(Action::InputChar('S'));
        app.update(Action::InputChar('P'));
        app.update(Action::InputChar('Y'));
        assert_eq!(app.state.ui.input_buffer, "SPY");
        assert_eq!(app.state.ui.cursor_pos, 3);

        app.update(Action::Backspace);
        assert_eq!(app.state.ui.input_buffer, "SP");
        assert_eq!(app.state.ui.cursor_pos, 2);

        app.update(Action::ClearInput);
        assert_eq!(app.state.ui.input_buffer, "");
        assert_eq!(app.state.ui.cursor_pos, 0);
    }

    #[test]
    fn test_kill_switch_state_transition() {
        let mut app = App::new(None);
        assert!(!app.state.ui.kill_prompt_open);
        assert!(!app.state.risk.killswitch_halted);

        app.update(Action::PromptKillSwitch);
        assert!(app.state.ui.kill_prompt_open);

        app.update(Action::ConfirmKillSwitch);
        assert!(!app.state.ui.kill_prompt_open);
        assert!(app.state.risk.killswitch_halted);
        assert!(app.state.risk.local_emergency_halt);
        assert_eq!(app.state.risk.status, "HALTED");

        // Stale pre-halt bridge snapshot (killswitch_halted=false) must NOT clear local halt
        let mut stale_snap = crate::bridge::protocol::StateSnapshot::default();
        stale_snap.risk.status = "SAFE".into();
        stale_snap.risk.killswitch_halted = false;
        app.state.apply_snapshot(stale_snap);
        assert!(app.state.risk.killswitch_halted);
        assert_eq!(app.state.risk.status, "HALTED");

        // Once bridge confirms HALTED, subsequent unlock snapshot is honored
        let mut halted_snap = crate::bridge::protocol::StateSnapshot::default();
        halted_snap.risk.status = "HALTED".into();
        halted_snap.risk.killswitch_halted = true;
        app.state.apply_snapshot(halted_snap);
        assert!(app.state.risk.killswitch_halted);
        assert!(!app.state.risk.local_emergency_halt);

        let mut unlocked_snap = crate::bridge::protocol::StateSnapshot::default();
        unlocked_snap.risk.status = "SAFE".into();
        unlocked_snap.risk.killswitch_halted = false;
        app.state.apply_snapshot(unlocked_snap);
        assert!(!app.state.risk.killswitch_halted);
        assert_eq!(app.state.risk.status, "SAFE");
    }

    #[test]
    fn test_snapshot_clears_stale_positions_orders_and_risk_values() {
        let mut app = App::new(None);
        let mut populated = crate::bridge::protocol::StateSnapshot::default();
        populated.portfolio.positions.push(crate::bridge::protocol::PositionInfo {
            symbol: "AAPL".into(),
            quantity: 10.0,
            avg_price: 150.0,
            current_price: 155.0,
            market_value: 1550.0,
            unrealized_pnl: 50.0,
            unrealized_pnl_pct: 3.33,
        });
        populated.orders.push(crate::bridge::protocol::OrderInfo {
            id: "ORD-1".into(),
            symbol: "AAPL".into(),
            side: "BUY".into(),
            qty: 10.0,
            price: 150.0,
            order_type: "LMT".into(),
            status: "OPEN".into(),
            timestamp: "00:00:00".into(),
        });
        populated.risk.var95_dollar = 1234.0;
        populated.risk.market_beta = 1.25;
        app.state.apply_snapshot(populated);
        assert_eq!(app.state.portfolio.positions.len(), 1);
        assert_eq!(app.state.orders.orders.len(), 1);
        assert_eq!(app.state.risk.var95_dollar, 1234.0);
        assert_eq!(app.state.risk.market_beta, 1.25);

        // Authoritative empty/zero snapshot must clear old values
        let empty = crate::bridge::protocol::StateSnapshot::default();
        app.state.apply_snapshot(empty);
        assert!(app.state.portfolio.positions.is_empty());
        assert!(app.state.orders.orders.is_empty());
        assert_eq!(app.state.risk.var95_dollar, 0.0);
        assert_eq!(app.state.risk.market_beta, 0.0);
    }

    #[test]
    fn test_disciplined_command_routing() {
        let mut app = App::new(None);

        // Test /agents navigation
        app.state.ui.input_buffer = "/agents".to_string();
        app.update(Action::SubmitInput);
        assert_eq!(app.state.nav.current_view, ViewId::Agents);

        // Test /models navigation
        app.state.ui.input_buffer = "/models".to_string();
        app.update(Action::SubmitInput);
        assert_eq!(app.state.nav.current_view, ViewId::Models);

        // Test /broker navigation to System
        app.state.ui.input_buffer = "/broker".to_string();
        app.update(Action::SubmitInput);
        assert_eq!(app.state.nav.current_view, ViewId::System);

        // Test /mcp defers to runtime registry (never hardcoded CONNECTED)
        app.state.ui.input_buffer = "/mcp".to_string();
        app.update(Action::SubmitInput);
        assert_eq!(app.state.nav.current_view, ViewId::Home);
        assert!(!app.state.research.turns.is_empty());
        let last_turn = app.state.research.turns.last().unwrap();
        assert!(last_turn.1.contains("runtime registry"));

        // Test /auth vault check
        app.state.ui.input_buffer = "/auth".to_string();
        app.update(Action::SubmitInput);
        assert!(app.state.research.turns.last().unwrap().1.contains("AES-256-GCM"));

        // Test /home navigation
        app.state.ui.input_buffer = "/home".to_string();
        app.update(Action::SubmitInput);
        assert_eq!(app.state.nav.current_view, ViewId::Home);

        // Test /clear clears turns back to empty State A
        app.state.ui.input_buffer = "/clear".to_string();
        app.update(Action::SubmitInput);
        assert!(app.state.research.turns.is_empty());
    }

    #[test]
    fn test_tick_cursor_blink_synchronization() {
        let mut app = App::new(None);
        assert_eq!(app.state.ui.tick_count, 0);

        app.update(Action::Tick);
        assert_eq!(app.state.ui.tick_count, 1);

        app.update(Action::Tick);
        app.update(Action::Tick);
        assert_eq!(app.state.ui.tick_count, 3);
    }

    #[test]
    fn test_markets_watchlist_navigation_and_quote_cache() {
        let mut app = App::new(None);
        app.update(Action::Navigate(ViewId::Markets));
        assert_eq!(app.state.nav.current_view, ViewId::Markets);
        assert_eq!(app.state.market.selected_idx, 0);
        let first_sym = app.state.market.watchlist[0].clone();
        let second_sym = app.state.market.watchlist[1].clone();
        assert_eq!(app.state.market.active_symbol, first_sym);

        app.update(Action::TableNext);
        assert_eq!(app.state.market.selected_idx, 1);
        assert_eq!(app.state.market.active_symbol, second_sym);

        let q = crate::bridge::protocol::QuoteResponse {
            symbol: second_sym.clone(),
            price: 512.34,
            change: 4.5,
            change_pct: 0.89,
            status: "AVAILABLE".into(),
            ..Default::default()
        };
        app.update(Action::QuoteReceived(Box::new(q)));
        assert!(app.state.market.quotes_cache.contains_key(&second_sym));
        assert_eq!(app.state.market.quotes_cache[&second_sym].price, 512.34);

        app.update(Action::TablePrev);
        assert_eq!(app.state.market.selected_idx, 0);
        assert_eq!(app.state.market.active_symbol, first_sym);
    }
}

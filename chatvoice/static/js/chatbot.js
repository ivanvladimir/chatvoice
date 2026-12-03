document.addEventListener('alpine:init', () => {
    Alpine.data('chatbotApp', (url_start = null, url_ws = null, config = {}) => ({
        messages: [],
        url_start: url_start, 
        url_ws: url_ws,
        
        // ─── Configurable Options ───
        roomName: config.roomName || 'Conversación',
        // Hidden until the server confirms this user may see debug data.
        showDebug: false,
        _templateAllowsDebug: config.showDebug !== undefined ? config.showDebug : true,
        showExport: config.showExport !== undefined ? config.showExport : true,
        // Off when the project disables it or the visitor asks for reduced motion.
        enableUserTypingAnimation: (config.enableUserTypingAnimation !== undefined ? config.enableUserTypingAnimation : true)
            && !window.matchMedia('(prefers-reduced-motion: reduce)').matches,
        emojiPickerEnabled: config.emojiPicker !== undefined ? config.emojiPicker : true,
        presenceEnabled: config.presence !== undefined ? config.presence : true,
        userTypingSpeed: config.userTypingSpeed || 25, // ms per character
        
        inputText: '',
        isConnected: false,
        chatWs: null,
        showEmojiPicker: false,
        _isConnecting: false,
        _typingTimer: null,
        _activeTyping: null, // { msg, finish } for the bubble being typed
        _animationQueue: [],
        _isCurrentlyAnimating: false,
        _nextMessageId: 1, // Monotonic counter -- Date.now() collides when several
                            // messages (e.g. consecutive `say` commands) arrive
                            // within the same millisecond, and duplicate ids break
                            // Alpine's keyed x-for reconciliation (messages can
                            // vanish when a later message re-renders the list).
        debugMode: false,
        isThinking: false,
        isListening: false,
        logUrl: null,
        srAnnouncement: '', // text for the screen-reader live region
        _botSpokeThisTurn: false,       // author-only link to this run's transcript
        _ended: false,      // script finished or connection lost; no more turns
        _restarting: false, // suppress the "lost" notice when we close on purpose

        init() {
            this.$watch('messages', () => {
                this.$nextTick(() => this.scrollToBottom());
            });

            if (!this.url_start || !this.url_ws) {
                this.addSystemMessage('Este chat no está configurado correctamente.', 'error');
                return;
            }

            this.startChatSession();
        },

        _genId() {
            return this._nextMessageId++;
        },

        // ─── State Controls ───
        setThinking(state) {
            this.isThinking = state;
        },
        setListening(state) {
            this.isListening = state;
            if (state) {
                // A bot message this turn already cues the reply; announcing
                // again would cut that message off mid-read.
                if (!this._botSpokeThisTurn) this.announce('Te toca responder');
                this.isThinking = false;
                this.$nextTick(() => {
                    this.$refs.chatInput?.focus();
                });
            }
        },

        announce(text) {
            // Clear first so repeating the same text is announced again.
            this.srAnnouncement = '';
            this.$nextTick(() => { this.srAnnouncement = text; });
        },

        _plainText(html) {
            // DOMParser documents are inert: no image loads or handlers run.
            return new DOMParser().parseFromString(html, 'text/html').body.textContent || '';
        },

        // ─── Data Registration ───
        addSystemMessage(content, sysType = 'info') {
            this.messages.push({
                id: this._genId(),
                type: 'system', 
                content, 
                sysType,
                timestamp: new Date().toLocaleTimeString('es', { hour: '2-digit', minute: '2-digit' })
            });
        },

        addMessage(user, content, side) {
            const messageId = this._genId();
            const timestamp = new Date().toLocaleTimeString('es', { hour: '2-digit', minute: '2-digit' });
            
            // Apply typing animation ONLY to 'other' (system/bot)
            if (side === 'other' && this.enableUserTypingAnimation) {
                // Store the raw data temporarily
                const data = { id: messageId, user, content, timestamp };
                
                // If nothing is animating right now, start immediately
                if (!this._isCurrentlyAnimating) {
                    this._startNextAnimation(data);
                } else {
                    // Otherwise, add it to the waiting queue
                    this._animationQueue.push(data);
                }
            } else {
                // Standard instant push for user messages
                this.messages.push({
                    id: messageId, 
                    type: 'message', 
                    user, 
                    content, 
                    side,
                    timestamp
                });
            }
            
            if (side === 'other') {
                this.setThinking(false);
                this._botSpokeThisTurn = true;
                this.announce(`${user || 'Bot'}: ${this._plainText(content)}`);
            }
        },

        _startNextAnimation(data) {
            this._isCurrentlyAnimating = true;
            // The full (sanitized) HTML goes in at once; _typeIn() then hides and
            // re-reveals its text nodes, so tags are never cut mid-way.
            this.messages.push({
                id: data.id,
                type: 'message',
                user: data.user,
                content: data.content,
                fullContent: data.content, // kept for older project templates
                _typeIndex: 0,
                isAnimating: true,
                side: 'other',
                timestamp: data.timestamp
            });
            const messageObj = this.messages[this.messages.length - 1];
            this.$nextTick(() => this.scrollToBottom());
            // Project templates without the _typeIn x-init never start the
            // animation: finish so the queue keeps moving. A timeout, not
            // $nextTick, so the bubble's own x-init gets to run first.
            setTimeout(() => {
                if (messageObj.isAnimating && this._activeTyping?.msg !== messageObj) {
                    this._finishTyping(messageObj);
                }
            }, 100);
        },

        // Called from the bot bubble: x-init="msg.isAnimating && _typeIn($el, msg)".
        _typeIn(el, msg) {
            if (!msg.isAnimating) return;
            const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
            const parts = []; // [node, words[]]
            while (walker.nextNode()) {
                const node = walker.currentNode;
                parts.push([node, node.nodeValue.split(/(\s+)/)]);
                node.nodeValue = '';
            }
            let p = 0, w = 0;
            const speed = this.userTypingSpeed * 3;
            const step = () => {
                if (p >= parts.length) return this._finishTyping(msg);
                const [node, words] = parts[p];
                node.nodeValue += words[w++];
                if (w >= words.length) { p++; w = 0; }
                this._typingTimer = setTimeout(step, speed);
                this.scrollToBottom(false);
            };
            this._activeTyping = {
                msg,
                // Fill every node with its full text: used by skip and cancel.
                finish: () => parts.forEach(([node, words]) => { node.nodeValue = words.join(''); }),
            };
            step();
        },

        _finishTyping(msg) {
            clearTimeout(this._typingTimer);
            if (this._activeTyping?.msg === msg) this._activeTyping.finish();
            this._activeTyping = null;
            msg.isAnimating = false;
            const next = this._animationQueue.shift();
            if (next) this._startNextAnimation(next);
            else this._isCurrentlyAnimating = false;
        },

        // Tap/click on a typing bubble, or Esc: show the rest of the message now.
        skipTyping() {
            if (this._activeTyping) this._finishTyping(this._activeTyping.msg);
        },

        _cancelTypingAnimations() {
            clearTimeout(this._typingTimer);
            this._activeTyping?.finish();
            this._activeTyping = null;
            this.messages.forEach(m => { m.isAnimating = false; });
        },

        // Literal class names so Tailwind compiles them (template strings it can't see).
        tagClass(color) {
            return {
                primary: 'border-primary/30 bg-primary/10',
                secondary: 'border-secondary/30 bg-secondary/10',
                accent: 'border-accent/30 bg-accent/10',
                info: 'border-info/30 bg-info/10',
                success: 'border-success/30 bg-success/10',
                warning: 'border-warning/30 bg-warning/10',
                error: 'border-error/30 bg-error/10',
            }[color] || '';
        },

        addTags(payload) {
            if (typeof payload === 'string') {
                try {
                    payload = JSON.parse(payload);
                } catch (e) {
                    console.error("Failed to parse tags JSON string:", e);
                    this.messages.push({
                        id: this._genId(),
                        type: 'tags',
                        tags: [{ color: 'error', key: 'json_error', value: payload }],
                        timestamp: new Date().toLocaleTimeString('es', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
                    });
                    return;
                }
            }

            const colors = ['primary', 'secondary', 'accent', 'info', 'success', 'warning', 'error'];
            const typeKeys = Object.keys(payload);
            let flatTags = [];

            typeKeys.forEach((typeKey, index) => {
                const color = colors[index % colors.length];
                const val = payload[typeKey];

                if (typeof val === 'string' || typeof val === 'number') {
                    flatTags.push({ color, key: typeKey, value: String(val) });
                } 
                else if (Array.isArray(val)) {
                    val.forEach(item => {
                        flatTags.push({ color, key: typeKey, value: String(item) });
                    });
                } 
                else if (typeof val === 'object' && val !== null) {
                    Object.entries(val).forEach(([innerKey, innerVal]) => {
                        flatTags.push({ color, key: innerKey, value: String(innerVal) });
                    });
                }
            });

            this.messages.push({
                id: this._genId(),
                type: 'tags',
                tags: flatTags,
                timestamp: new Date().toLocaleTimeString('es', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
            });
        },

        addDivider(tag = '', message = '') {
            this.messages.push({
                id: this._genId(),
                type: 'divider', 
                tag: tag,
                message: message,
                timestamp: new Date().toLocaleTimeString('es', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
            });
        },

        // ─── Connection ───
        async startChatSession() {
            if (this._isConnecting) return;
            this._isConnecting = true;

            const jwtToken = localStorage.getItem('accessToken');
            if (!jwtToken) {
                this._isConnecting = false;
                this.addSystemMessage('Tu sesión expiró. Vuelve a entrar para continuar.', 'error');
                return;
            }

            try {
                this.addSystemMessage('Conectando…');

                const res = await fetch(this.url_start, {
                    method: 'POST',
                    headers: { 'Authorization': `Bearer ${jwtToken}` }
                });

                const body = await res.json().catch(() => ({}));
                if (!res.ok) {
                    if (res.status === 401) throw new Error('Tu sesión expiró. Vuelve a entrar para continuar.');
                    throw new Error(typeof body.detail === 'string'
                        ? body.detail
                        : 'No se pudo iniciar la conversación. Inténtalo de nuevo en un momento.');
                }
                // The server decides who may see debug data; the template flag can only hide it further.
                this.showDebug = this._templateAllowsDebug && !!body.can_debug;
                if (!this.showDebug) this.debugMode = false;
                this.logUrl = body.log_url || null;
                this.connectWebSocket();

            } catch (error) {
                this.addSystemMessage(error.message, 'error');
                this._isConnecting = false;
                this.setThinking(false);
            }
        },

        // Starts a fresh run of the script (the previous one stays in the log).
        restartChat() {
            this._restarting = true;
            if (this.chatWs && this.chatWs.readyState <= WebSocket.OPEN) this.chatWs.close();
            this._cancelTypingAnimations();
            this._animationQueue = [];
            this._isCurrentlyAnimating = false;
            this.messages = [];
            this._ended = false;
            this.isListening = false;
            this.isThinking = false;
            this.inputText = '';
            this.startChatSession();
        },

        _endConversation(lost) {
            if (this._ended) return;
            this._ended = true;
            this.isListening = false;
            this.setThinking(false);
            const text = lost ? 'La conversación se interrumpió.' : 'La conversación terminó.';
            this.addSystemMessage(text, 'end');
            this.announce(text);
        },

        connectWebSocket() {
            const wsUrl = this.url_ws;
            const ws = new WebSocket(wsUrl);
            this.chatWs = ws;
            this._restarting = false;

            ws.onopen = () => {
                this.isConnected = true;
                this._isConnecting = false;
                this.setThinking(false);
            };

            ws.onmessage = (event) => {
                const data = JSON.parse(event.data);
                
                if (data.type === 'message') {
                    this.addMessage(data.user, data.message, 'other');
                } 
                else if (data.type === 'tags') {
                    this.addTags(data.message);
                } 
                else if (data.type === 'divider') {
                    this.addDivider(data.tag, data.message);
                }
                else if (data.type === 'listen') {
                    this.setListening(true);
                }
                else if (data.type === 'end') {
                    this._endConversation(false);
                }
                else if (data.type === 'error') {
                    this.addSystemMessage('El bot encontró un error y no puede continuar.', 'error');
                    this.setThinking(false);
                }
            };

            ws.onclose = () => {
                // A restart already replaced this socket; its close is expected.
                if (ws !== this.chatWs || this._restarting) return;
                this.isConnected = false;
                this._isConnecting = false;
                this._endConversation(true);
            };
            // onerror is always followed by onclose, which reports the problem.
        },

        // ─── Interactions ───
        sendMessage() {
            const text = this.inputText.trim();
            // Only answer while the bot is listening; otherwise the text would be
            // consumed as the answer to the next, not-yet-asked question.
            if (this.isListening && this.chatWs && this.chatWs.readyState === WebSocket.OPEN && text) {
                this.setListening(false);
                this._botSpokeThisTurn = false;
                this.addMessage('Tú', text, 'user');
                this.chatWs.send(text);
                this.inputText = '';
                this.setThinking(true);
            }
        },

        scrollToBottom(smooth = true) {
            const container = this.$refs.chatMessages;
            // Instant while typing: a smooth scroll per word piles up animations.
            if (container) container.scrollTo({ top: container.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
        },
        
        handleKeyDown(event) {
            if (event.key === 'Escape') this.skipTyping();
            if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                this.sendMessage();
            }
        },
       
        // Kept for project templates that still show the trash button.
        clearChat() {
            if (!confirm('Esto solo oculta los mensajes en tu pantalla. La conversación sigue registrada. ¿Continuar?')) return;
            this._cancelTypingAnimations();
            this._animationQueue = [];       // Empty the waiting line
            this._isCurrentlyAnimating = false; // Reset the lock
            this.messages = [];
            this.addSystemMessage('Mensajes ocultos en esta pantalla.');
        },
        
        copyMessage(htmlContent) {
            const tempDiv = document.createElement("div");
            tempDiv.innerHTML = htmlContent;
            const text = tempDiv.innerText || tempDiv.textContent;
            
            navigator.clipboard.writeText(text).then(() => {
                document.dispatchEvent(new CustomEvent('show-toast', { detail: { message: 'Copiado al portapapeles', type: 'success' } }));
            });
        },
        
        getEmojis() { return ['😀', '😂', '🤔', '👍', '❤️', '🎉', '🔥', '✨', '😊', '🤝', '💡', '🚀']; },
        
        insertEmoji(emoji) {
            this.inputText += emoji;
            this.showEmojiPicker = false;
            this.$refs.chatInput?.focus();
        },
       
        exportChat() {
            let exportLines = [];

            this.messages.forEach(m => {
                if (m.type === 'message') {
                    const tempDiv = document.createElement("div");
                    tempDiv.innerHTML = m.content;
                    const cleanText = tempDiv.innerText || tempDiv.textContent;
                    exportLines.push(`[${m.timestamp}] ${m.user || 'Bot'}: ${cleanText}`);
                } 
                else if (m.type === 'divider' && this.debugMode) {
                    let dividerText = `\n--- [ ${m.tag || 'DEBUG STEP'} ] ---`;
                    if (m.message) {
                        const tempDiv = document.createElement("div");
                        tempDiv.innerHTML = m.message;
                        const cleanMsg = tempDiv.innerText || tempDiv.textContent;
                        dividerText += `\n> ${cleanMsg.trim()}`;
                    }
                    exportLines.push(dividerText);
                } 
                else if (m.type === 'tags' && this.debugMode) {
                    if (m.tags && m.tags.length > 0) {
                        const tagsStr = m.tags.map(t => `${t.key}=${t.value}`).join(' | ');
                        exportLines.push(`[Tags] ${tagsStr}`);
                    }
                }
            });

            const text = exportLines.join('\n');
            
            const blob = new Blob([text], { type: 'text/plain' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a'); 
            a.href = url; 
            a.download = `chat-${new Date().toISOString().slice(0,10)}.txt`; 
            a.click();
            URL.revokeObjectURL(url);
        }
    }));
});

document.addEventListener('show-toast', (e) => {
    if (window.authAppInstance) {
        window.authAppInstance.showToast(e.detail.message, e.detail.type);
    }
});

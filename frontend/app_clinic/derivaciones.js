/**
 * Necesita atención: lo que el bot no pudo resolver y espera a la secretaria.
 *
 * Historia: la bandeja existió (sep/2026) y se sacó porque el bot se quedaba
 * callado esperando a alguien que no se enteraba. Volvió el 30/11/2026 porque
 * el único teléfono del consultorio es el mismo WhatsApp del bot: "llamá al
 * consultorio" no tenía salida. Ahora:
 *   - el bot NO se queda mudo: al paciente le dice que la secretaria le
 *     responde por el mismo chat y sigue atendiendo lo demás;
 *   - la secretaria contesta desde WhatsApp Web como siempre (el bot se calla
 *     solo en ese chat cuando ella escribe);
 *   - acá ve qué la espera, con aviso sonoro, y lo devuelve al bot al terminar.
 */
const MOTIVOS = {
    identidad: { texto: 'Turno que no encuentro', clase: 'badge-pending' },
    pedido_de_persona: { texto: 'Pidió hablar con alguien', clase: 'badge-confirmed' },
    clinico: { texto: 'Dolor o urgencia', clase: 'badge-cancelled' },
    dato_faltante: { texto: 'Precio u otro dato', clase: 'badge-pending' },
    otro: { texto: 'Archivo u otra consulta', clase: 'badge-confirmed' },
};

Router.register('derivaciones', async (container) => {
    container.innerHTML = `
        <div class="page-header">
            <h1>Necesita atención</h1>
            <div class="page-header-actions" style="display:flex;gap:1rem;align-items:center;">
                <label style="font-size:.85rem;color:var(--slate-500);display:flex;align-items:center;gap:.4rem;">
                    "Abrir chat" usa:
                    <select id="modo-chat" class="form-control" style="width:auto;padding:.25rem .5rem;font-size:.85rem;"></select>
                </label>
                <button class="btn btn-sm btn-secondary" id="btn-avisos">🔔 Activar avisos</button>
                <label style="font-size:.85rem;color:var(--slate-500);display:flex;align-items:center;gap:.4rem;">
                    <input type="checkbox" id="ver-resueltas"> Ver también las resueltas
                </label>
            </div>
        </div>
        <div class="card">
            <p style="font-size:.85rem;color:var(--slate-500);margin-bottom:.75rem;">
                Chats que el asistente no pudo resolver solo. Al paciente ya se le dijo que le
                respondés <b>por el mismo WhatsApp</b>. Tocá <b>Abrir chat</b>, contestale desde
                WhatsApp Web (el asistente se calla solo en ese chat) y al terminar tocá
                <b>Listo</b>: el asistente vuelve a atender ese número.
                <br>💡 Con WhatsApp Web ya abierto, dejá <b>Copiar el número</b>: no abre otra sesión,
                solo pegás el número en el buscador. Si en esta computadora está la <b>app de WhatsApp</b>,
                elegila y el chat se abre directo.
            </p>
            <div id="derivaciones-tabla"><div class="loading-page"><div class="spinner"></div></div></div>
        </div>`;

    document.getElementById('ver-resueltas').addEventListener('change', (e) => {
        DerivacionesPage.cargar(e.target.checked);
    });
    const selModo = document.getElementById('modo-chat');
    selModo.innerHTML = Object.entries(DerivacionesPage.MODOS_CHAT)
        .map(([v, t]) => `<option value="${v}">${t}</option>`).join('');
    selModo.value = DerivacionesPage.modoChat();
    selModo.addEventListener('change', () => localStorage.setItem('silprodent-modo-chat', selModo.value));
    const btnAvisos = document.getElementById('btn-avisos');
    DerivacionesPage.pintarBotonAvisos(btnAvisos);
    btnAvisos.addEventListener('click', async () => {
        await DerivacionesPage.pedirPermisoAvisos();
        DerivacionesPage.pintarBotonAvisos(btnAvisos);
        DerivacionesPage.sonar();
    });
    DerivacionesPage.cargar(false);
});

const DerivacionesPage = {
    _ultimosPendientes: null,

    // WhatsApp Web en una pestaña con nombre fijo: se reusa en vez de abrir
    // una nueva por cada caso.
    linkChat(tel) {
        return `https://web.whatsapp.com/send?phone=${encodeURIComponent(tel)}`;
    },

    estadoBot(d) {
        if (d.estado === 'resuelta') return '';
        if (d.bot_en_atencion_humana) {
            return `<div style="font-size:.75rem;color:var(--slate-500);margin-top:.2rem;">🔕 Asistente callado hasta que toques Listo</div>`;
        }
        if (d.bot_pausado_hasta) {
            const hasta = new Date(d.bot_pausado_hasta + 'Z');
            return `<div style="font-size:.75rem;color:var(--slate-500);margin-top:.2rem;">🔕 Asistente callado hasta ${hasta.toLocaleTimeString('es-AR', {hour: '2-digit', minute: '2-digit', hour12: false})}</div>`;
        }
        return `<div style="font-size:.75rem;color:var(--slate-500);margin-top:.2rem;">🤖 Asistente activo en este chat</div>`;
    },

    async cargar(incluirResueltas = false) {
        try {
            const filas = await API.getDerivaciones(incluirResueltas);
            UI.tabla('derivaciones-tabla', {
                filas,
                porPagina: 20,
                vacio: incluirResueltas
                    ? 'No hay casos registrados'
                    : 'No hay nada esperando 👌',
                filaAttrs: d => d.estado === 'resuelta' ? 'style="opacity:.55"' : '',
                columnas: [
                    // created_at viene en UTC sin zona: con la "Z" se muestra en hora local.
                    {titulo: 'Cuándo', valor: d => new Date(d.created_at + 'Z'),
                     html: d => UI.formatDateTime(d.created_at + 'Z')},
                    {titulo: 'Quién', valor: d => d.paciente || d.telefono,
                     html: d => `<div>${UI.escape(d.paciente || 'Sin ficha')}</div>` +
                        `<div style="font-size:.8rem;color:var(--slate-500);">${UI.escape(d.telefono || '—')}</div>`},
                    {titulo: 'Motivo', valor: d => (MOTIVOS[d.motivo] || {}).texto || d.motivo,
                     html: d => {
                        const m = MOTIVOS[d.motivo] || MOTIVOS.otro;
                        return `<span class="badge ${m.clase}">${m.texto}</span>`;
                     }},
                    {titulo: 'Qué dijo', valor: d => d.resumen,
                     html: d => `<div>${UI.escape(d.resumen)}</div>` + (d.datos_aportados
                        ? `<div style="font-size:.8rem;color:var(--slate-500);margin-top:.2rem;">
                             Ya dio: ${UI.escape(d.datos_aportados)}</div>`
                        : '')},
                    {titulo: 'Estado', valor: d => d.estado,
                     html: d => (d.estado === 'resuelta'
                        ? `<span class="badge badge-completed">Resuelta</span>` +
                          (d.resuelta_por ? `<div style="font-size:.75rem;color:var(--slate-500);">${UI.escape(d.resuelta_por)}</div>` : '')
                        : d.respondida_en_whatsapp
                            ? '<span class="badge badge-confirmed">Ya le escribiste</span>'
                            : '<span class="badge badge-pending">Esperando</span>') + this.estadoBot(d)},
                    {titulo: '', orden: false, valor: () => '',
                     html: d => d.estado === 'resuelta' ? '' : `
                        <div style="display:flex;flex-direction:column;gap:.3rem;">
                            ${d.telefono ? `<button class="btn btn-sm btn-primary" onclick="DerivacionesPage.abrirChat('${d.id}', '${UI.escape(d.telefono)}')">Abrir chat</button>` : ''}
                            ${(d.bot_en_atencion_humana || d.bot_pausado_hasta) ? '' : `<button class="btn btn-sm btn-secondary" onclick="DerivacionesPage.tomar('${d.id}')">Callar asistente</button>`}
                            <button class="btn btn-sm btn-secondary" onclick="DerivacionesPage.resolver('${d.id}')">Listo ✓</button>
                        </div>`},
                ],
            });
            this.actualizarBadge(filas);
        } catch (err) {
            document.getElementById('derivaciones-tabla').innerHTML =
                `<div class="empty-state"><div class="empty-state-text">Error: ${UI.escape(err.message)}</div></div>`;
        }
    },

    recargar() {
        if (document.getElementById('derivaciones-tabla')) {
            this.cargar(document.getElementById('ver-resueltas')?.checked || false);
        }
    },

    // Cómo se abre el chat (pedido de Claudio 30/11: "que no abra siempre una
    // sesión nueva"). Ninguna página puede manejar una pestaña de WhatsApp Web
    // ya abierta: WhatsApp corta el vínculo con quien la abrió
    // (Cross-Origin-Opener-Policy) y no se deja embeber. Probado: con nombre
    // de ventana fijo igual abre otra. Por eso se elige el modo y se recuerda
    // en esta computadora:
    //   app   → whatsapp://send: la app de escritorio, ya abierta, va directo al chat
    //   copiar→ copia el número; se pega en el buscador de la pestaña de WhatsApp Web
    //   web   → web.whatsapp.com en una pestaña nueva (pide "Usar aquí")
    MODOS_CHAT: {
        app: 'App de WhatsApp (escritorio)',
        copiar: 'Copiar el número (WhatsApp Web ya abierto)',
        web: 'WhatsApp Web en pestaña nueva',
    },

    modoChat() {
        const m = localStorage.getItem('silprodent-modo-chat');
        return this.MODOS_CHAT[m] ? m : 'copiar';
    },

    async copiar(texto) {
        try {
            await navigator.clipboard.writeText(texto);
            return true;
        } catch (e) {
            // Sin permiso de portapapeles: se muestra para copiar a mano.
            window.prompt('Copiá el número:', texto);
            return false;
        }
    },

    async abrirChat(id, tel) {
        const modo = this.modoChat();
        const numero = String(tel).replace(/\D/g, '');
        if (modo === 'app') {
            window.location.href = `whatsapp://send?phone=${numero}`;
        } else if (modo === 'web') {
            window.open(this.linkChat(numero), '_blank');
        } else if (await this.copiar('+' + numero)) {
            UI.toast(`Número +${numero} copiado: pasá a WhatsApp Web, tocá 🔍 Buscar y pegalo (Ctrl+V)`, 'success');
        }
        this.tomar(id, true);
    },

    // Abrir el chat = tomarlo: el asistente se calla ahí para no pisarse.
    async tomar(id, silencioso = false) {
        try {
            await API.tomarDerivacion(id);
            if (!silencioso) UI.toast('El asistente no va a contestar en ese chat', 'success');
            setTimeout(() => this.recargar(), 600);
        } catch (err) { if (!silencioso) UI.toast(err.message, 'error'); }
    },

    async resolver(id) {
        const ok = await UI.confirm(
            'Listo',
            '¿Ya lo atendiste? Se saca de la lista y el asistente vuelve a contestar en ese chat.');
        if (!ok) return;
        try {
            await API.resolverDerivacion(id, { por: (API.user || {}).email || null, devolver_al_bot: true });
            UI.toast('Listo, el asistente vuelve a atender ese número', 'success');
            this.recargar();
        } catch (err) { UI.toast(err.message, 'error'); }
    },

    actualizarBadge(filas) {
        const pendientes = (filas || []).filter(d => d.estado === 'pendiente');
        const badge = document.getElementById('badge-derivaciones');
        if (badge) {
            badge.textContent = pendientes.length || '';
            badge.style.display = pendientes.length ? '' : 'none';
        }
        const base = document.title.replace(/^\(\d+\) /, '');
        document.title = pendientes.length ? `(${pendientes.length}) ${base}` : base;

        // Aviso solo por casos NUEVOS (no en la primera carga ni por los que ya estaban).
        const ids = new Set(pendientes.map(d => d.id));
        if (this._ultimosPendientes) {
            const nuevos = pendientes.filter(d => !this._ultimosPendientes.has(d.id));
            if (nuevos.length) this.avisar(nuevos);
        }
        this._ultimosPendientes = ids;
    },

    avisar(nuevos) {
        this.sonar();
        if ('Notification' in window && Notification.permission === 'granted') {
            const d = nuevos[0];
            const m = (MOTIVOS[d.motivo] || MOTIVOS.otro).texto;
            const n = new Notification(nuevos.length > 1 ? `${nuevos.length} chats necesitan atención` : `Necesita atención: ${m}`, {
                body: `${d.paciente || d.telefono || ''} — ${(d.resumen || '').slice(0, 120)}`,
                tag: 'silprodent-atencion',
            });
            n.onclick = () => { window.focus(); Router.navigate('derivaciones'); n.close(); };
        }
    },

    // Dos tonos cortos, sin archivos de audio.
    sonar() {
        try {
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            [0, 0.18].forEach((t, i) => {
                const o = ctx.createOscillator(), g = ctx.createGain();
                o.frequency.value = i ? 880 : 660;
                g.gain.setValueAtTime(0.0001, ctx.currentTime + t);
                g.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + t + 0.02);
                g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + t + 0.16);
                o.connect(g).connect(ctx.destination);
                o.start(ctx.currentTime + t);
                o.stop(ctx.currentTime + t + 0.17);
            });
        } catch (e) { /* sin audio: queda el contador */ }
    },

    async pedirPermisoAvisos() {
        if ('Notification' in window && Notification.permission === 'default') {
            try { await Notification.requestPermission(); } catch (e) { /* navegador viejo */ }
        }
    },

    pintarBotonAvisos(btn) {
        if (!btn) return;
        const ok = 'Notification' in window && Notification.permission === 'granted';
        btn.textContent = ok ? '🔔 Avisos activados (probar sonido)' : '🔔 Activar avisos';
    },

    // El contador del menú se actualiza aunque no estés en la pantalla: si no,
    // nadie se entera de que hay alguien esperando.
    async revisarPendientes() {
        try {
            const filas = await API.getDerivaciones(false);
            this.actualizarBadge(filas);
            if (document.getElementById('derivaciones-tabla')) this.recargar();
        } catch (e) { /* sin conexión: el contador espera al próximo ciclo */ }
    },
};

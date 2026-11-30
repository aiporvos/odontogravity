/**
 * API Service - HTTP client for Silprodent Backend
 */
const API = {
    BASE_URL: '/api',
    token: null,
    user: null,

    init() {
        const stored = localStorage.getItem('dsp_auth');
        if (stored) {
            const data = JSON.parse(stored);
            this.token = data.token;
            this.user = data.user;
        }
    },

    setAuth(token, user) {
        this.token = token;
        this.user = user;
        localStorage.setItem('dsp_auth', JSON.stringify({ token, user }));
    },

    clearAuth() {
        this.token = null;
        this.user = null;
        localStorage.removeItem('dsp_auth');
    },

    isAuthenticated() {
        return !!this.token;
    },

    headers() {
        const h = { 'Content-Type': 'application/json' };
        if (this.token) h['Authorization'] = `Bearer ${this.token}`;
        return h;
    },

    async request(method, path, body = null) {
        const opts = { method, headers: this.headers(), cache: 'no-store' };
        if (body && method !== 'GET') opts.body = JSON.stringify(body);

        const url = path.startsWith('/api') ? path : `${this.BASE_URL}${path}`;
        const res = await fetch(url, opts);

        if (res.status === 401) {
            this.clearAuth();
            window.location.reload();
            throw new Error('Sesión expirada');
        }

        if (!res.ok) {
            const errData = await res.json().catch(() => ({}));
            const err = new Error(this.errorMessage(errData, res.status));
            // Se expone el status para poder distinguir un 409 (sobreturno: se
            // puede confirmar igual) de otros errores (404, feriado, etc.) sin
            // tener que parsear el texto del mensaje.
            err.status = res.status;
            // Un 409 de horario ocupado viene con `puede_sobreturno` en el
            // detalle: es la señal de que la operación se puede reintentar con
            // force. Va como dato y no dentro del texto para no depender de
            // cómo esté redactado el mensaje.
            const detail = errData && errData.detail;
            if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
                err.puedeSobreturno = detail.puede_sobreturno === true;
                // Alta de paciente con un nombre que ya existe: vienen las
                // fichas cargadas para que quien decide las pueda ver.
                err.puedeDuplicar = detail.puede_duplicar === true;
                err.yaExisten = detail.ya_existen || [];
            }
            throw err;
        }

        return res.json();
    },

    // En un error de validacion (422) FastAPI manda "detail" como una lista de
    // objetos; al pasarla a Error() se veia "[object Object]" en el toast.
    errorMessage(errData, status) {
        const detail = errData && errData.detail;
        if (typeof detail === 'string') return detail;
        // Un detalle estructurado (el 409 de horario ocupado) trae el texto en
        // `message`; sin esto el toast mostraba "Error 409" a secas.
        if (detail && typeof detail === 'object' && !Array.isArray(detail) && detail.message) {
            return detail.message;
        }
        if (Array.isArray(detail) && detail.length) {
            return detail
                .map(d => {
                    const field = Array.isArray(d.loc) ? d.loc[d.loc.length - 1] : null;
                    return field ? `${field}: ${d.msg}` : d.msg;
                })
                .filter(Boolean)
                .join(' · ');
        }
        return `Error ${status}`;
    },

    get(path) { return this.request('GET', path); },
    post(path, body) { return this.request('POST', path, body); },
    put(path, body) { return this.request('PUT', path, body); },
    del(path) { return this.request('DELETE', path); },

    // ── Auth ──
    async login(email, password) {
        const formData = new URLSearchParams();
        formData.append('username', email);
        formData.append('password', password);

        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: formData,
        });

        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || 'Error al iniciar sesión');
        }

        const data = await res.json();
        this.setAuth(data.access_token, data.user);
        return data;
    },

    // ── Clinic ──
    // El backend pagina (200 fichas como maximo). Los buscadores del panel
    // tienen que mandar `q` y dejar que filtre el servidor: filtrar en el
    // navegador solo mira la primera pagina.
    getPatients(q = '', limit = 0) {
        const params = new URLSearchParams();
        if (q) params.set('q', q);
        if (limit) params.set('limit', limit);
        const qs = params.toString();
        return this.get(`/clinic/patients${qs ? `?${qs}` : ''}`);
    },
    // Todas las fichas, recorriendo el paginado del servidor. La lista de
    // Pacientes las necesita todas para poder ordenar y paginar de verdad: con
    // una sola pagina, "ordenar por apellido" ordena 50 de 475 y el resto no
    // aparece nunca. El tope existe para que un error del servidor no deje al
    // navegador pidiendo paginas para siempre.
    async getAllPatients(q = '', tope = 5000) {
        const porPagina = 200;
        const todas = [];
        for (let skip = 0; skip < tope; skip += porPagina) {
            const params = new URLSearchParams({ skip, limit: porPagina });
            if (q) params.set('q', q);
            const pagina = await this.get(`/clinic/patients?${params}`);
            todas.push(...pagina);
            if (pagina.length < porPagina) break;
        }
        return todas;
    },

    contarPatients(q = '') {
        return this.get(`/clinic/patients/count${q ? `?q=${encodeURIComponent(q)}` : ''}`);
    },
    getDerivaciones(incluirResueltas = false) {
        return this.get(`/clinic/derivaciones${incluirResueltas ? '?incluir_resueltas=true' : ''}`);
    },
    resolverDerivacion(id, datos) {
        return this.post(`/clinic/derivaciones/${id}/resolver`, datos);
    },
    tomarDerivacion(id) {
        return this.post(`/clinic/derivaciones/${id}/tomar`, {});
    },
    getPatient(id) { return this.get(`/clinic/patients/${id}`); },
    createPatient(data) { return this.post('/clinic/patients', data); },
    updatePatient(id, data) { return this.put(`/clinic/patients/${id}`, data); },
    deletePatient(id) { return this.del(`/clinic/patients/${id}`); },

    getAppointments(params = {}) {
        const q = new URLSearchParams();
        Object.entries(params).forEach(([k, v]) => { if (v) q.append(k, v); });
        return this.get(`/clinic/appointments?${q.toString()}`);
    },
    getAppointment(id) { return this.get(`/clinic/appointments/${id}`); },
    createAppointment(data) { return this.post('/clinic/appointments', data); },
    updateAppointment(id, data) { return this.put(`/clinic/appointments/${id}`, data); },
    deleteAppointment(id) { return this.del(`/clinic/appointments/${id}`); },
    deleteAppointmentPermanent(id) { return this.del(`/clinic/appointments/${id}/permanente`); },

    getOdontogram(patientId) { return this.get(`/clinic/odontogram/${patientId}`); },
    createOdontogramEntry(data) { return this.post('/clinic/odontogram', data); },
    createOdontogramEntriesBulk(data) { return this.post('/clinic/odontogram/bulk', data); },
    updateOdontogramEntry(id, data) { return this.put(`/clinic/odontogram/${id}`, data); },
    deleteOdontogramEntry(id) { return this.del(`/clinic/odontogram/${id}`); },

    getProfessionals() { return this.get('/clinic/professionals'); },
    search(q) { return this.get(`/clinic/search?q=${encodeURIComponent(q)}`); },

    // ── Admin ──
    getUsers() { return this.get('/admin/users'); },
    createUser(data) { return this.post('/admin/users', data); },
    updateUser(id, data) { return this.put(`/admin/users/${id}`, data); },
    deleteUser(id) { return this.del(`/admin/users/${id}`); },

    getAdminProfessionals() { return this.get('/admin/professionals'); },
    getProfessionalSchedule(id) { return this.get(`/admin/professionals/${id}/schedule`); },
    saveProfessionalSchedule(id, blocks) { return this.put(`/admin/professionals/${id}/schedule`, blocks); },
    createProfessional(data) { return this.post('/admin/professionals', data); },
    updateProfessional(id, data) { return this.put(`/admin/professionals/${id}`, data); },
    deleteProfessional(id) { return this.del(`/admin/professionals/${id}`); },

    getLocations() { return this.get('/admin/locations'); },
    createLocation(data) { return this.post('/admin/locations', data); },
    deleteLocation(id) { return this.del(`/admin/locations/${id}`); },

    getInsurances() { return this.get('/clinic/insurances'); },
    createInsurance(data) { return this.post('/clinic/insurances', data); },
    updateInsurance(id, data) { return this.put(`/clinic/insurances/${id}`, data); },
    deleteInsurance(id) { return this.del(`/clinic/insurances/${id}`); },

    // Tipos de consulta: que dura cada motivo y que especialidad lo atiende.
    // Vivia hardcodeado en el backend; ahora la clinica lo edita solo.
    getTiposConsulta() { return this.get('/admin/tipos-consulta'); },
    createTipoConsulta(data) { return this.post('/admin/tipos-consulta', data); },
    updateTipoConsulta(id, data) { return this.put(`/admin/tipos-consulta/${id}`, data); },
    deleteTipoConsulta(id) { return this.del(`/admin/tipos-consulta/${id}`); },

    getConfigs() { return this.get('/admin/configs'); },
    getEstadoClaves() { return this.get('/admin/configs/claves'); },
    setConfig(key, value, description = '') { return this.post('/admin/configs', { key, value, description }); },
    setConfigsBulk(values) { return this.post('/admin/configs/bulk', values); },
    // Subconjunto no sensible editable por el personal de clínica (recepción)
    getBotSettings() { return this.get('/clinic/bot-settings'); },
    setBotSettings(data) { return this.post('/clinic/bot-settings', data); },

    // Horarios y ausencias
    getSchedule() { return this.get('/clinic/schedule'); },
    saveSchedule(blocks) { return this.put('/clinic/schedule', blocks); },
    getTimeOff() { return this.get('/clinic/time-off'); },
    createTimeOff(data) { return this.post('/clinic/time-off', data); },
    deleteTimeOff(id) { return this.del(`/clinic/time-off/${id}`); },
    getRescheduleList() { return this.get('/clinic/reschedule-list'); },

    // Feriados
    getClinicLocations() { return this.get('/clinic/locations'); },
    getAgendaConfig() { return this.get('/clinic/agenda-config'); },
    getHolidays() { return this.get('/clinic/holidays'); },
    createHoliday(data) { return this.post('/clinic/holidays', data); },
    deleteHoliday(id) { return this.del(`/clinic/holidays/${id}`); },
};

API.init();

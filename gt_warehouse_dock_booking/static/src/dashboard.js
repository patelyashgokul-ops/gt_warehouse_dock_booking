import { Component, onWillStart, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";

export class DockControlCenter extends Component {
    static template = "gt_warehouse_dock_booking.ControlCenter";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ options: null, data: null, loading: false, error: "", dockSort: "dock",
            filters: { company_id: "", warehouse_id: "", dock_id: "", preset: "today",
                date_from: "", date_to: "", operation_type: "", booking_type: "",
                carrier_id: "", responsible_user_id: "", state: "", grouping: "day" } });
        this.request = 0;
        onWillStart(async () => {
            try {
                this.state.options = await this.orm.call("gt.dock.dashboard", "get_filter_options", []);
                this.state.filters.company_id = String(this.state.options.company_id);
                await this.refresh();
            } catch (error) { this.state.error = error.data?.message || error.message || "Unable to load reporting options."; }
        });
    }

    scope() {
        const f = this.state.filters;
        return { company_id: Number(f.company_id), warehouse_ids: f.warehouse_id ? [Number(f.warehouse_id)] : [],
            dock_ids: f.dock_id ? [Number(f.dock_id)] : [], preset: f.preset, date_from: f.date_from,
            date_to: f.date_to, operation_type: f.operation_type, booking_type: f.booking_type,
            carrier_id: f.carrier_id ? Number(f.carrier_id) : false,
            responsible_user_id: f.responsible_user_id ? Number(f.responsible_user_id) : false,
            state: f.state, grouping: f.grouping };
    }

    get warehouses() { return this.state.options.warehouses.filter(w => w.company_id === Number(this.state.filters.company_id)); }
    get docks() { return this.state.options.docks.filter(d => this.warehouses.some(w => w.id === d.warehouse_id) && (!this.state.filters.warehouse_id || d.warehouse_id === Number(this.state.filters.warehouse_id))); }
    get dockRows() {
        const key = this.state.dockSort;
        return [...this.state.data.docks].sort((a,b) => key === "dock" ? a.dock.localeCompare(b.dock) : key === "appointments" ? b.performance.appointments - a.performance.appointments : (b.utilization ?? -1) - (a.utilization ?? -1));
    }
    companyChanged() { this.state.filters.warehouse_id = ""; this.state.filters.dock_id = ""; this.state.filters.carrier_id = ""; this.state.filters.responsible_user_id = ""; }
    warehouseChanged() { this.state.filters.dock_id = ""; }
    updateFilter(key, event) {
        this.state.filters[key] = event.target.value;
        if (key === "company_id") { this.companyChanged(); }
        if (key === "warehouse_id") { this.warehouseChanged(); }
    }

    async refresh() {
        const sequence = ++this.request;
        this.state.loading = true;
        this.state.error = "";
        const filters = this.scope();
        try {
            const data = await this.orm.call("gt.dock.dashboard", "get_dashboard", [filters]);
            if (sequence === this.request) { this.state.data = data; this.lastFilters = filters; }
        } catch (error) {
            if (sequence === this.request) { this.state.error = error.data?.message || error.message || "Refresh failed. Please try again."; }
        } finally { if (sequence === this.request) { this.state.loading = false; } }
    }

    fmt(value) { return value === null || value === undefined ? "N/A" : typeof value === "number" ? value.toLocaleString(undefined, {maximumFractionDigits: 2}) : value; }
    async drill(metric) {
        try { await this.action.doAction(await this.orm.call("gt.dock.dashboard", "get_drilldown", [this.lastFilters, metric])); }
        catch (error) { this.state.error = error.data?.message || error.message; }
    }
    async openBooking(id) { await this.action.doAction({type: "ir.actions.act_window", res_model: "gt.dock.booking", res_id: id, views: [[false, "form"]]}); }
    async printReport() {
        const f = this.lastFilters;
        const p = this.state.data.periods;
        // Date presets are resolved server-side per warehouse. Wizard dates are explicit.
        await this.action.doAction("gt_warehouse_dock_booking.action_report_wizard", {additionalContext: {
            default_company_id: f.company_id, default_warehouse_ids: [[6, 0, f.warehouse_ids]], default_dock_ids: [[6, 0, f.dock_ids]],
            default_preset: f.preset, default_state: f.state || false,
            default_date_from: p[0]?.date_from, default_date_to: p[0]?.date_to,
            default_operation_type: f.operation_type || false, default_booking_type: f.booking_type || false,
            default_carrier_id: f.carrier_id, default_responsible_user_id: f.responsible_user_id }});
    }
    bar(value, maximum) { return `width: ${maximum ? Math.max(0, Math.min(100, value / maximum * 100)) : 0}%`; }
    get maxAppointments() { return Math.max(1, ...this.state.data.trends.map(t => t.performance.appointments)); }
    get trendCharts() {
        return [
            ["waiting", "Average finalized waiting · minutes", false],
            ["turnaround", "Average finalized turnaround · minutes", false],
            ["utilization", this.state.data.capacity_label + " · %", true],
            ["late_rate", "Late arrival rate · %", true],
            ["no_show_rate", "Finalized no-show rate · %", true],
            ["loading", "Loading appointments", false],
            ["unloading", "Unloading appointments", false],
        ].map(([key, title, percentage]) => {
            const values = this.state.data.trends.map(t => ({
                period: t.period,
                value: key === "utilization" ? t.capacity.utilization : ["waiting", "turnaround"].includes(key) ? t.performance[key].average : t.performance[key],
                samples: ["waiting", "turnaround"].includes(key) ? t.performance[key].count : key === "late_rate" ? t.performance.late_samples : key === "no_show_rate" ? t.performance.resolved_attendance : null,
            }));
            return {key, title, values, maximum: percentage ? 100 : Math.max(1, ...values.map(v => v.value ?? 0))};
        });
    }
}
registry.category("actions").add("gt_dock_dashboard", DockControlCenter);

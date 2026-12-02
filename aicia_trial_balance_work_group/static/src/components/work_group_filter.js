import { patch } from "@web/core/utils/patch";
import { AccountReportFilters } from "@account_reports/components/account_report/filters/filters";

patch(AccountReportFilters.prototype, {
    onWorkGroupChange(ev) {
        const value = ev.target.value;
        this.filterClicked({
            optionKey: "work_group_id",
            optionValue: value === "" ? null : Number(value),
            reload: true,
        });
    },
});

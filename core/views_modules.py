"""Settings -> Modules: switch whole parts of the application on, to
read-only, or off (SaaS plan, phase 1). See core/modules.py."""
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views import View

from core import modules
from core.models import SiteConfig
from core.permissions import TreasurerRequiredMixin


class ModuleSettingsView(TreasurerRequiredMixin, View):
    template_name = "core/module_settings.html"
    permission_message = "Only a treasurer can change which modules are on."

    def get(self, request):
        return render(request, self.template_name, self._context())

    def _context(self):
        stored = SiteConfig.get().module_states or {}
        effective = modules.states()
        licensed = modules.licensed_modules()
        kept = modules.licence_readonly_modules()
        rows = []
        for m in modules.OPTIONAL:
            chosen = stored.get(m.key, modules.ON)
            if chosen not in modules.STATES:
                chosen = modules.ON
            held_by = [modules.get(d).label for d in m.depends
                       if effective.get(d) != modules.ON]
            rows.append({
                "module": m,
                "chosen": chosen,
                "effective": effective[m.key],
                "effective_label": modules.STATE_LABELS[effective[m.key]],
                "licensed": m.key in licensed,
                "kept_readonly": m.key in kept,
                "needs": [modules.get(d).label for d in m.depends],
                "held_by": held_by,
                "needed_by": sorted(modules.get(d).label
                                    for d in modules.dependants(m.key)),
            })
        return {"rows": rows, "core": modules.get(modules.CORE),
                "states": [(s, modules.STATE_LABELS[s]) for s in modules.STATES]}

    def post(self, request):
        cfg = SiteConfig.get()
        before = dict(cfg.module_states or {})
        licensed = modules.licensed_modules()
        new = before.copy()
        for m in modules.OPTIONAL:
            field = f"state_{m.key}"
            if m.key not in licensed or field not in request.POST:
                continue  # disabled or absent controls retain their stored state
            submitted = request.POST.getlist(field)
            if len(submitted) != 1 or submitted[0] not in modules.STATES:
                messages.error(request, f"Choose one state for {m.label}. Nothing was saved.")
                return redirect("module_settings")
            if submitted[0] == modules.ON:
                new.pop(m.key, None)
            else:
                new[m.key] = submitted[0]
        if new == before:
            messages.info(request, "No change to the modules.")
            return redirect("module_settings")
        cfg.module_states = new
        cfg.save(update_fields=["module_states", "updated_at"])
        changed = []
        for m in modules.OPTIONAL:
            old_v, new_v = before.get(m.key, modules.ON), new.get(m.key, modules.ON)
            if old_v != new_v:
                changed.append(f"{m.label}: {modules.STATE_LABELS[new_v].lower()}")
        messages.success(request, "Modules saved — " + "; ".join(changed) + ". "
                         "Nothing was deleted; switching a module back on "
                         "restores it as it was.")
        return redirect("module_settings")

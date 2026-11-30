"""Configure and resolve implementation-native RAN telemetry."""

from importlib.resources import files

from ifran.utils.k8s import build_k8s_safe

# NADOR's OAI charts: IFRAN's, with the metrics-parser sidecar that turns the gNB's stats files into Prometheus metrics
OAI_CHARTS = files("nador") / "assets" / "ran" / "oai"
OAI_CHART_TYPES = ("gnb", "cu", "cu_cp", "cu_up", "du")

OCUDU_LAYERS = {
    "gnb": ("app_usage", "e1ap", "pdcp", "sched", "rlc", "mac", "executor", "du_low", "ru"),
    "cu": ("app_usage",),
    "cu_cp": ("app_usage",),
    "cu_up": ("app_usage", "pdcp"),
    "du": ("app_usage", "sched", "mac", "rlc", "du_low", "ru"),
}


def use_oai_charts(component) -> bool:
    """Point an OAI gNB, CU, CU-CP, CU-UP or DU without a chart of its own at NADOR's OAI charts; whether it changed."""
    oai = str(component.implementation) == "oai" and str(component.type) in OAI_CHART_TYPES
    if not oai or component.custom_chart_path:
        return False
    component.custom_chart_path = str(OAI_CHARTS / f"oai-{component.type}")
    component.custom_rendered_files = [str(OAI_CHARTS / "values.yaml.j2"), str(OAI_CHARTS / "config.yaml.j2")]
    return True


def configure_ran_kpis(ran, config) -> None:
    """Prepare the RAN's KPIs before ``ran.deploy()`` (called by ``configure_ran_monitoring``).

    An OAI component without a chart of its own gets NADOR's OAI charts, whose metrics-parser sidecar exports its KPIs
    (a chart of its own is left as it is); an OCUDU component gets its native JSON stream turned on. This only updates
    the supplied manager's configuration; it does not contact or restart a cluster.
    """
    if not config.metrics.ran_kpis:
        return
    for name, component in ran.deployment_model.ran.components.items():
        if str(component.implementation) == "oai":
            if component.is_installed and not component.custom_chart_path:
                raise ValueError(f"{name}: configure RAN KPIs before deploying the RAN (NADOR's OAI charts)")
            use_oai_charts(component)
            continue
        if str(component.implementation) != "ocudu":
            continue
        advanced = component.advanced_config
        data = advanced.model_dump(exclude_none=True) if advanced is not None else {}
        original = data.copy()
        metrics = dict(data.get("metrics") or {})
        layers = dict(metrics.get("layers") or {})
        for layer in OCUDU_LAYERS[str(component.type)]:
            layers.setdefault(f"enable_{layer}", True)
        metrics.update(enable_json=True, layers=layers)
        remote = dict(data.get("remote_control") or {})
        remote.update(enabled=True, bind_addr="0.0.0.0", port=config.metrics.ran_kpis.ocudu_port)
        data.update(metrics=metrics, remote_control=remote)
        if component.is_installed:
            if data != original:
                raise ValueError(f"{name}: configure RAN KPIs before deploying the RAN")
            continue
        validated = type(component).model_validate(component.model_dump() | {"advanced_config": data})
        component.advanced_config = validated.advanced_config


def ocudu_sources(model) -> list[dict]:
    """Resolve every OCUDU radio component, not just packet-capture targets."""
    if not model.monitoring.metrics.ran_kpis:
        return []
    sources = []
    for name, component in model.ran.components.items():
        if str(component.implementation) != "ocudu":
            continue
        if not component.namespace:
            raise ValueError(f"{name}: RAN namespace is unresolved")
        advanced = component.advanced_config
        remote = (advanced.remote_control if advanced is not None else None) or {}
        metrics = (advanced.metrics if advanced is not None else None) or {}
        if not metrics.get("enable_json") or not remote.get("enabled"):
            raise ValueError(f"{name}: call nador.configure_ran_monitoring(ran, config) before ran.deploy()")
        if remote.get("bind_addr", "127.0.0.1") in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"{name}: OCUDU metrics must bind to the pod network, not loopback")
        target = next((t for t in model.monitoring.targets if t.category == "ran" and t.component == name), None)
        sources.append(
            {
                "component": name,
                "kind": str(component.type),
                "namespace": component.namespace,
                "selector": (target.selector if target else None) or {"app": build_k8s_safe(f"ocudu-{name}")},
                "source_service": build_k8s_safe(f"ocudu-source-{name}"),
                "exporter": build_k8s_safe(f"ocudu-metrics-{name}"),
                "port": remote.get("port", 8001),
            }
        )
    if str(model.ran.implementation) == "ocudu" and not sources:
        raise ValueError("ran_kpis requires at least one deployed OCUDU RAN component")
    return sources

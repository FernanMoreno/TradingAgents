"""Model-free operational commands for execution, Trade Republic, and simulation."""

import typer

from cli.exec_commands import exec_app
from cli.simulation_commands import sim_app
from cli.tr_doctor import register_command as register_tr_doctor
from cli.traderepublic_commands import tr_app

app = typer.Typer(
    name="TradingAgents",
    help="Execution, Trade Republic, and offline simulation commands.",
    no_args_is_help=True,
)
app.add_typer(exec_app, name="exec")
app.add_typer(sim_app, name="sim")
app.add_typer(tr_app, name="traderepublic")
register_tr_doctor(app)


if __name__ == "__main__":
    app()

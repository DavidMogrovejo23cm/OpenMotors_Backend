"""Restricciones críticas también en bases existentes; no corrige datos silenciosamente."""
import re
from sqlalchemy import inspect, text

RULES = {
    'productos': {
        'ck_productos_stock': 'stock >= 0 AND stock_reservado >= 0 AND stock_reservado <= stock',
        'ck_productos_precios': 'costo >= 0 AND pvp >= 0',
    },
    'pagos_orden': {'ck_pagos_orden_monto': 'monto > 0'},
    'registros': {'ck_registros_estado_pago': 'estado IN (0, 1, 2, 3) AND monto_pagado >= 0'},
}


def migrate_integrity(engine):
    with engine.begin() as conn:
        inspector = inspect(conn)
        for table, rules in RULES.items():
            if not inspector.has_table(table):
                continue
            for name, condition in rules.items():
                if conn.execute(text(f'SELECT COUNT(*) FROM {table} WHERE NOT ({condition})')).scalar_one():
                    raise RuntimeError(f'Integridad inválida en {table}: {name}. Revise los datos antes de migrar.')
                if conn.dialect.name == 'postgresql':
                    existing = {c['name'] for c in inspector.get_check_constraints(table)}
                    if name not in existing:
                        conn.execute(text(f'ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({condition})'))
                elif conn.dialect.name == 'sqlite':
                    # SQLite no permite ADD CONSTRAINT. Triggers equivalentes para INSERT/UPDATE.
                    new_condition = condition
                    for column in ('stock_reservado', 'stock', 'costo', 'pvp', 'monto_pagado', 'estado', 'monto'):
                        new_condition = re.sub(rf'(?<![.\w]){column}\b', f'NEW.{column}', new_condition)
                    for action in ('INSERT', 'UPDATE'):
                        conn.execute(text(f'''CREATE TRIGGER IF NOT EXISTS {name}_{action.lower()}
                            BEFORE {action} ON {table} WHEN NOT ({new_condition})
                            BEGIN SELECT RAISE(ABORT, '{name}'); END'''))

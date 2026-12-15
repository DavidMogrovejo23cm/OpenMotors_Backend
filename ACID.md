# Auditoría e implementación ACID — OpenMotors

Fecha: 2026-12-15. Cambios locales; no se ejecutaron migraciones ni restauraciones en la base del usuario ni se desplegó al servidor.

## Resultado y alcance

Se encontraron confirmaciones intermedias al componer servicios (alta de vehículo + alertas, entrega + mantenimiento, venta + comprobante), aislamiento insuficiente para decisiones simultáneas en SQLite y falta de restricciones SQL para algunos invariantes. Que PostgreSQL y SQLite sean motores transaccionales no hacía atómica cada operación del sistema.

El recorrido HTTP ahora usa una unidad de trabajo SQL por petición. Se exige FastAPI >=0.118.0 para mantener viva la dependencia de sesión hasta enviar la respuesta; la confirmación se realiza antes de ese envío. Este documento distingue las garantías implementadas de lo que requiere validación en el servidor y de los efectos externos que SQL no puede revertir.

| Principio | Implementación | Comprobación |
| --- | --- | --- |
| Atomicidad | `TransactionSession.commit()` hace `flush` dentro de HTTP. `TransactionMiddleware` confirma una sola vez, después de construir/validar la respuesta y antes de sus encabezados. Excepciones, respuestas HTTP >=400 o fallos de confirmación revierten todos los cambios SQL. Los comandos fuera de HTTP conservan `commit` normal. El arranque confirma sus datos semilla una sola vez y aborta si falla. | Fallo tras un commit interno, respuesta 400 explícita y error de confirmación final. |
| Consistencia | Validaciones de dominio, referencias e identificadores únicos existentes, más restricciones de stock, reservas, precios, pagos positivos y estados válidos. La migración también protege tablas existentes; si hay datos incompatibles, se detiene sin cambiarlos silenciosamente. | Escrituras SQL inválidas rechazadas y migración idempotente. |
| Aislamiento | PostgreSQL usa `SERIALIZABLE`. SQLite utiliza transacciones explícitas y `BEGIN IMMEDIATE` antes de leer en peticiones de escritura; las lecturas conservan snapshots transaccionales. Conflictos de serialización, bloqueo y deadlock abortan y responden 409 con `reintentable`. | Diez peticiones concurrentes sobre el mismo saldo, lectura sin datos sucios y prueba PostgreSQL opcional. |
| Durabilidad | SQLite mantiene WAL, `synchronous=FULL` y claves foráneas activas por conexión. PostgreSQL fuerza `synchronous_commit=on` en cada conexión. El despliegue conserva PostgreSQL y evidencias en volúmenes. | Confirmación visible antes de responder, reapertura tras salida abrupta de un proceso e `integrity_check`. |

Un conflicto concurrente no se reejecuta automáticamente. El cliente debe actualizar y repetir la operación; pagos e inventario conservan sus claves de idempotencia existentes. Ante una desconexión con resultado incierto, consultar el estado o repetir con la misma clave, nunca generar otra sin verificar.

## Correo y archivos

- Los correos generados durante una petición se escriben en `correos_pendientes` en la misma transacción que la operación. Un rollback descarta también el correo. Un worker reclama mensajes con un identificador de lease, envía fuera de la transacción SQL y reintenta con espera creciente. Tras un reinicio recupera mensajes pendientes y leases vencidos.
- Hay hasta diez intentos. `FALLIDO` requiere intervención/reenvío; la aceptación de un correo en cola no significa entrega. Los comprobantes distinguen `queued` de `sent`. El contenido HTML se vacía al alcanzar un estado terminal para reducir la retención de datos sensibles.
- La entrega es **al menos una vez**: si el proveedor acepta el mensaje y el proceso cae antes de guardar el resultado, puede reenviarse. No se garantiza entrega exactamente una vez al proveedor externo.
- Las imágenes anteriores se borran después del commit. Una carga nueva se elimina si la petición aborta. Un fallo de limpieza puede dejar un archivo huérfano; no se elimina la evidencia anterior mientras sus referencias SQL puedan revertirse.
- Al restaurar evidencias, el directorio previo se conserva hasta confirmar y se recupera si la transacción aborta. SQLite difiere la validación de referencias durante la restauración, sin desactivar permanentemente las claves foráneas.
- SQL, el sistema de archivos, Supabase y los proveedores de correo **no comparten una transacción ACID distribuida**. Una caída del equipo durante el reemplazo de directorios requiere recuperación con el respaldo preventivo/directorio previo. No se presenta esta compensación como atomicidad frente a cualquier fallo físico.

## Migración y operación

Al arrancar, `Base.metadata.create_all` crea la cola y `migrate_integrity` instala restricciones PostgreSQL o triggers SQLite equivalentes en tablas existentes. En PostgreSQL validar también:

```sql
SHOW fsync;
SHOW full_page_writes;
SHOW synchronous_commit;
SHOW transaction_isolation;
```

Los tres primeros deben estar en `on`. El aislamiento de las conexiones de la aplicación debe ser `serializable`. La configuración global de otras herramientas puede ser distinta. Los respaldos continúan siendo necesarios: ACID no evita borrados autorizados, pérdida del disco, corrupción física o eliminación del volumen.

Consultar la cola sin exponer el contenido del mensaje:

```sql
SELECT estado, COUNT(*) FROM correos_pendientes GROUP BY estado;
```

Las peticiones de escritura SQLite se serializan; para carga concurrente se recomienda el PostgreSQL previsto en `deployment/compose.yaml`. Los procesos externos que escriban directamente en SQL deben respetar también transacciones e invariantes entre tablas: los triggers/checks no reemplazan todas las reglas de negocio.

## Resultados de esta revisión

- Suite completa del backend: **262 aprobadas y 1 omitida** en la ejecución final (216,01 s). La prueba PostgreSQL de concurrencia se añadió después de esa colección; al ejecutar su archivo completo, las **2 pruebas PostgreSQL se omitieron** por falta de `PG_TEST_DATABASE_URL`.
- Pruebas específicas de ACID: **12 aprobadas**; incluyen abortos posteriores a commits internos, errores HTTP, fallo de confirmación, escrituras simultáneas, lecturas sin datos sucios, persistencia tras salida de proceso, correo con rollback y recuperación de evidencias.
- Frontend: **17 archivos de pruebas aprobados**, comprobación de tipos, ESLint del archivo modificado en este cambio y compilación de producción correctos.
- La compilación conserva el aviso de tamaño de algunos paquetes. La suite Python conserva una advertencia de deprecación de Starlette/TestClient; no son fallos de las pruebas.
- No se validaron PostgreSQL real, pérdida física de energía ni entrega real de correo. SQLite en memoria sirve para pruebas y no tiene durabilidad entre procesos.

## Validación reproducible

Desde `OpenMotors_Backend`:

```sh
.venv/bin/python scripts/run_tests.py --sandbox-polling tests/test_acid.py -q
.venv/bin/python scripts/run_tests.py --sandbox-polling -q
```

`--sandbox-polling` solo evita un bloqueo del selector ASGI en el entorno restringido, sin simular respuestas HTTP.

PostgreSQL tiene pruebas adicionales en `tests/test_postgresql_staging.py`, condicionadas por `PG_TEST_DATABASE_URL`. **Debe apuntar a una base desechable:** la prueba preexistente de restauración recrea tablas. En esta sesión Docker no es accesible (`permission denied` sobre `/var/run/docker.sock`), por lo que esas pruebas quedan pendientes de ejecución en un PostgreSQL real.

Las pruebas con SQLite y salida de un proceso no simulan una pérdida de energía del hardware. Las garantías físicas dependen además del servidor, el almacenamiento y su configuración.

## Referencias verificadas

- [SQLAlchemy: límites de transacción y commit/rollback](https://docs.sqlalchemy.org/en/20/orm/session_transaction.html).
- [SQLAlchemy: modo transaccional de SQLite y control explícito de BEGIN](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#transactions-with-sqlite-and-the-sqlite3-driver).
- [PostgreSQL 17: aislamiento y conflictos de serialización](https://www.postgresql.org/docs/17/transaction-iso.html).
- [SQLite: synchronous y durabilidad en WAL](https://www.sqlite.org/pragma.html#pragma_synchronous).
- [FastAPI: ciclo de vida de dependencias con yield desde 0.118.0](https://fastapi.tiangolo.com/advanced/advanced-dependencies/#dependencies-with-yield-and-streamingresponse-technical-details).

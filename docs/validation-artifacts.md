# Artefactos de validación locales

Los recibos de ejecución, logs, capturas y reportes históricos de
`docs/validation/`, `docs/structural-validation/` y `docs/benchmark-evidence/`
se conservan localmente y están ignorados por Git. Los enlaces históricos hacia
esos directorios requieren los artefactos locales.

Las pruebas de Python y sus fixtures siguen versionados. El corpus adversarial
que consumen las pruebas estructurales vive en
`tests/structural/fixtures/catalog-adversarial-cases.json`.

La implementación Rust y sus herramientas de migración fueron retiradas por
decisión del proyecto. Su código, planes y verificadores pueden consultarse en
el historial de Git anterior a la retirada. Los recibos locales históricos no
se eliminan ni se restauran como parte del CI de Python.

Guardar nuevas ejecuciones en un directorio local ignorado; incorporar a los
fixtures versionados sólo las entradas y observaciones necesarias para las
pruebas de regresión.

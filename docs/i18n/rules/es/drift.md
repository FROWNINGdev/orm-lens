# Deriva de esquema (Schema drift)

`orm-lens drift --path .` responde una sola pregunta: **¿las migraciones siguen describiendo los modelos?**

Django ya responde esto con `makemigrations --check`. Pero eso requiere un módulo de configuración funcional, un registro de apps importable y todas las dependencias de terceros instaladas. En un clon limpio, un entorno virtual roto o un trabajo de CI que deliberadamente no arranca el proyecto, esa respuesta no está disponible justo cuando actuar sobre ella sería más barato.

ORM Lens lo comprueba desde el código fuente. Dentro de cada app, sigue las dependencias de migración que puede leer de forma estática. Entre las migraciones listas para reproducir, ordena por prefijo numérico y luego por nombre de archivo. Usa `CreateModel`, `AddField`, `RemoveField`, `RenameField`, `DeleteModel` y `RenameModel` para construir el estado de modelos y campos que compara con `models.py`.

Una lista de dependencias asignada mediante una variable, como `dependencies = DEPS`, se omite durante el análisis estático. Esto puede cambiar el orden de reproducción y hacer que un campo migrado parezca ausente. Si un resultado de deriva es inesperado, compara el orden de reproducción con el orden de migraciones de Django.

`AlterField` no se reproduce: cambia el tipo o las opciones de una columna, nunca si el campo existe, así que no puede producir deriva en este sentido.

## Dos direcciones, y solo una bloquea

| Deriva | Significado | Código de salida |
|---|---|---|
| Declarado en `models.py`, nunca migrado | Alguien editó un modelo y olvidó `makemigrations`. La columna no existirá; la primera consulta que la toque fallará. | **1** |
| Modelo declarado en el código, ausente del estado de migraciones reproducido | La deriva afecta a la tabla completa. | **1** |
| Migrado, ya no declarado | Una columna que nada lee. Normalmente inofensiva; a veces una eliminación a medias que aún conserva `NOT NULL`. | 0 |
| Creado por migraciones, modelo no encontrado | Tabla obsoleta, o el modelo vive fuera del árbol analizado. | 0 |

La regla estricta de bloqueo es deliberada. El análisis estático no puede ver campos que Django calcula al importar — clases base abstractas resueltas mediante metaclases, campos inyectados por mixins de terceros o modelos intercambiables. Esos aparecen como «extra en migraciones», y fallar un build por ellos enseñaría a pasar `--exit-zero` de forma permanente, lo que cuesta más de lo que aporta la comprobación.

`id` se ignora en ambas direcciones: Django lo añade salvo que se indique lo contrario, así que una migración que lo omite no es deriva.

## Uso

```bash
orm-lens drift --path .            # texto, código de salida 1 en deriva bloqueante
orm-lens drift --format json       # legible por máquina
orm-lens drift --exit-zero         # informar sin fallar el build
```

```
!! blocking — models declare something no migration creates; it will not exist at runtime
 ~ advisory — migrations keep something models no longer declare; harmless at runtime

!! blog.post:
     declared but never migrated: author
       the column will be missing at runtime

summary: 1 model(s) drifted, 1 blocking, 2 migration(s) replayed
```

Cada entrada lleva una marca, y la leyenda superior explica su significado — `orm-lens drift --help` imprime las mismas dos líneas. La leyenda se omite cuando no hay deriva, ya que nada está marcado.

Las entradas bloqueantes se ordenan primero, de modo que lo que rompe producción aparece justo después de la leyenda. En JSON no hay nada que decodificar: cada entrada trae `"blocking": true | false` directamente.

## En CI

```yaml
- uses: FROWNINGdev/orm-lens@action-v1
  with:
    command: drift
```

Sin base de datos, sin módulo de configuración, sin dependencias instaladas — la misma razón por la que el resto de esta herramienta corre en un clon limpio.

## Formato JSON

```jsonc
{
  "drifted": [
    {
      "app": "blog",
      "model": "post",
      "missingInMigrations": ["author"],
      "missingInModels": [],
      "onlyInModels": false,
      "onlyInMigrations": false,
      "blocking": true
    }
  ],
  "summary": { "apps": 1, "migrations": 2, "drifted": 1, "blocking": 1 }
}
```

## Límites que conviene conocer

- **Una app sin carpeta `migrations` no se comprueba.** No hay nada con qué comparar sus modelos, así que no cambian el código de salida, aunque Django pidiera una primera migración. La excepción es un espacio de trabajo donde otra app con la misma etiqueta sí tiene migraciones: los modelos de ambas se comparan juntos.
- **Por modelo, por app.** Los destinos de `ForeignKey` entre apps no se resuelven; la deriva se mide contra el conjunto propio de campos de cada modelo.
- **Una migración que no se puede analizar se omite, no es fatal.** Un archivo mal formado no debe vaciar el estado completo de una app — pero sus operaciones faltarán en la reproducción, lo que puede mostrar deriva que no es real.
- **Campos añadidos fuera de `models.py`** — `add_to_class`, mixins aplicados en tiempo de ejecución — se leen como «migrados pero no declarados». Precisamente por eso esa dirección no bloquea.

## Relacionado

- [`migration-risk`](../../../rules/migrations.md) — ¿es peligroso ejecutar una migración individual?
- [`blast-radius`](https://github.com/FROWNINGdev/orm-lens/blob/main/docs/rules/blast-radius.md) — ¿qué impacta un cambio de esquema?

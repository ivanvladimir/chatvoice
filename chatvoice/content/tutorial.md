---
title: Tu primer bot
active_page: documentation
active_menu: documentation
toc: true
---

# Tu primer bot

En diez minutos tendrás un bot que saluda, pregunta el nombre, lo recuerda para la próxima vez y conversa con el modelo de lenguaje. Para los detalles de cada comando, consulta la [referencia](documentation).

## Crea el proyecto { #crear }

En **Mis proyectos**, pulsa **Crear proyecto** y dale un nombre. El proyecto nace como borrador: solo tú y tu equipo pueden abrirlo. Pulsa **Editar** en su tarjeta para abrir sus archivos.

Un proyecto es una carpeta. Lo único obligatorio es `main.yaml`:

```text
mi_bot/
├── main.yaml          # el guion
└── resources/
    └── messages.yaml  # textos que el bot puede decir
```

## Escribe el guion { #guion }

Abre `main.yaml` y deja esto:

```yaml
settings:
  _name_system: "Ana"

script:
  - say "¡Hola! Soy Ana. ¿Cómo te llamas?"
  - listen nombre
  - say "Encantada de conocerte, {nombre}."
```

Cada línea de `script` empieza con un comando:

* `say` muestra un mensaje.
* `listen nombre` espera la respuesta y la guarda en la variable `nombre`.
* `{nombre}` dentro de un texto se sustituye por su valor.

Guarda con **Ctrl + S**. Al guardar, el editor revisa el YAML y los comandos, y te dice qué línea falla. Vuelve a **Mis proyectos** y pulsa **Probar** para conversar con tu bot.

## Recuerda al usuario { #recordar }

Las variables se borran al terminar la sesión. Para que el bot no vuelva a preguntar el nombre, guárdalo con `remember` y pregunta solo si aún no existe. Mueve la pregunta a una **estrategia**, un bloque con nombre que `solve` ejecuta:

```yaml
settings:
  _name_system: "Ana"

strategies:
  pedir_nombre:
    - say "¿Cómo te llamas?"
    - listen nombre | remember

script:
  - say "¡Hola! Soy Ana."
  - if not nombre then solve pedir_nombre
  - say "Encantada de verte, {nombre}."
```

`listen nombre | remember` escucha y guarda lo escuchado. La próxima vez que abras el chat con la misma cuenta, `nombre` ya tendrá valor y el `if` se salta la pregunta.

## Varía los mensajes { #plantillas }

En lugar de escribir el texto en el guion, puedes ponerlo en una **plantilla** con varias versiones; el bot elige una al azar. Crea `resources/messages.yaml`:

```yaml
saludo:
  - MSG:
      - TEXT: "¡Hola! Soy {_settings['_name_system']}."
  - MSG:
      - TEXT: "¡Buenas! Aquí {_settings['_name_system']}."
```

Declárala en `main.yaml` y úsala por su nombre:

```yaml
templates:
  - messages.yaml

script:
  - say saludo
```

## Conversa con el modelo de lenguaje { #llm }

`llm` envía un texto al modelo, junto con el historial de la conversación. La respuesta **no se muestra sola**: encadénala con `| say`.

```yaml
script:
  - say saludo
  - if not nombre then solve pedir_nombre
  - say "¿Cómo estás hoy, {nombre}?"
  - listen estado
  - llm "Responde con empatía, en una frase, a alguien que está {estado}" | say
```

Para prompts largos, guárdalos en `resources/prompts.yaml` y llámalos por su nombre, igual que las plantillas. Ver [Plantillas y prompts](documentation#plantillas).

## Revisa las conversaciones { #revisar }

Cada mensaje queda registrado. En la tarjeta del proyecto, **Conversaciones** muestra las transcripciones y **Estadísticas** los totales. Para que el bot analice cada conversación al terminar y deje un resumen en su ficha, añade `cleanup`:

```yaml
cleanup:
  - llm "Resume esta conversación en un párrafo" | save_document "Resumen" "resumen"
```

## Siguientes pasos

* Un ejemplo completo: [prueba el bot de demostración](/chat/hello_world); su código está en `conversations/hello_world` del repositorio de chatvoice.
* Funciones de Python propias: [`exec`](documentation#exec).
* Repetir hasta que se cumpla algo: [`while`](documentation#condiciones).
* Si algo falla: [Errores comunes](documentation#errores).

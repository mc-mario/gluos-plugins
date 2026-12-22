# Projects

A project is a note, and a capture finds its project. Off until you turn it on in Settings ›
Plugins; no model is called by the plugin itself, it reads no note's text and keeps no table or
record of its own: everything it brings is a field, a list or a question of the core's.

## What it brings

- **Fields**: *Project* (a note: the project something belongs to) and *Goes here* (one line saying
  what belongs to a project, which is what System 1 reads to choose).
- **Lists**: *Projects* (every live note tagged `project`, as a table with *Goes here*), *Unsorted*
  (notes you wrote that have no *Project* yet, newest first; the projects themselves are not in
  it) and *Project notes* (every note that has a *Project*; a project's page narrows it to its own).
- **A question**: *Which project is this for?*, asked of each note you finish writing. Its options
  are your projects, each described by its *Goes here*, and *None of these*.
- **A command**: *New project*.

## How to make a project

1. Open the Command Bar and type the project's name: **New project “GlueOS”** is offered.
   Pressing it makes a note with that title, tagged `project`, with an empty *Goes here*, and opens
   it to write in. Its page holds two lists placed *With this note* by *Project*: your To do (once
   your space has one) and *Project notes*. *New note* on either, and the bar's *New note in
   GlueOS* while the page is open, make notes that already point to it.
2. Write in *Goes here* what belongs there ("feedback and ideas about GlueOS"). A project with
   nothing there is still offered, but System 1 has only its name to go on.
3. Or tag any note `project` yourself (in its Tags, or `#project` in its text): it is a
   project too, and joins the question's options on its own.
4. Archive a project and it leaves the options at once; the notes that pointed to it keep their
   *Project*.

## How a capture is sorted

When a note you wrote is finished, System 1 reads it once against your projects and picks the one
it is for, or *None of these* (its threshold starts at 80 %, the lowest that made no wrong mark on
the owner's notes and a day of captures, PRJ.6; change it under Settings › Assistant ›
Classifications):

- sure enough: *Project* is set by itself, and a line in *What was done* says "Project set to
  <project>", with Undo;
- close: the note offers the choice and waits for your answer (a correction teaches it);
- not close, or *None of these*: nothing happens, and the note shows in *Unsorted*.

You may also set *Project* by hand on any note; a note that already holds one (set by hand, or made
inside a project) is not asked. A project made with *New project* is the plugin's note, so it is
never asked; one you tagged yourself is, and is never one of its own options.

Turning the plugin off archives its lists and removes its question; the fields and every value
stay.

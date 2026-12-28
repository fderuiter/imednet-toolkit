Browse Studies in the terminal app
==================================

.. index::
   ! tui
   ! terminal

The terminal app shows Studies, Sites, Subjects and Jobs in one screen.

.. include:: /_includes/source_install.rst

Open it with made-up data:

.. code-block:: bash

   imednet tui --simulation

.. image:: /assets/tui-light.svg
   :alt: Terminal window with a list of three Studies, the Site and Subject of the selected Study beside it, and an empty Jobs table below.

To use your own data, set your keys as in :ref:`Use your own data <connect-your-account>` and leave out
``--simulation``.

Find a Subject
--------------

1. Move to a Study with the arrow keys and press ``Enter``. Its Sites and Subjects load.
2. Press ``Tab`` to go to **Sites**. Press ``Enter`` on a Site to show only its Subjects.
3. Press ``Enter`` on the same Site again to show every Subject.

If a list is cut short, press ``a`` to load the rest.

Follow a Job
------------

When you upload Records, iMednet gives you a batch ID. To see how the upload is going:

1. Press ``4`` to go to **Jobs**, then ``Shift+Tab`` to reach the batch ID box.
2. Type the batch ID and press ``Enter``. The Job appears in the table.
3. Press ``Enter`` again to see its dates and any Records that failed.

You can also open the app with the batch ID:

.. code-block:: bash

   imednet tui DEMO-STUDY --batch BATCH-1 --simulation

Keys
----

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Key
     - What it does
   * - ``Tab``
     - Go to the next panel. ``Shift+Tab`` goes back.
   * - ``1`` to ``5``
     - Go to Studies, Sites, Subjects, Jobs or Logs.
   * - ``/``
     - Search.
   * - ``r``
     - Get the latest data.
   * - ``a``
     - Load the rest of a long list.
   * - ``p``
     - Switch profile.
   * - ``v``
     - Compare the Study with Veeva Vault. See :doc:`veeva_vault`.
   * - ``d`` or ``h``
     - Turn dark colors or high contrast on or off.
   * - ``?``
     - Show all the keys.
   * - ``q``
     - Leave.

If something goes wrong
-----------------------

* **The colors are hard to read:** open it with ``imednet tui --high-contrast``.
* **It will not open in a script or a CI job:** it needs a real terminal. Use
  :doc:`the list commands <cli>` instead.

For every panel and key in detail, see :doc:`/reference/cli_behavior`.

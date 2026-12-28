Neo4j Export Example
====================

.. include:: /_includes/source_install.rst

Export ``Study`` ``Record`` items into a Neo4j property graph preserving the
``Study → Subject → Visit → Record`` hierarchy for scheduled ``Visit`` items,
normalizing ``visit_id <= 0`` to ``None`` so unscheduled ``Record`` nodes link
directly via ``(:Subject)-[:HAS_RECORD]->(:Record)``, and keying ``as_sdtm=True``
domain nodes on ``(STUDYID, DOMAIN, USUBJID, *SEQ)`` (or ``(STUDYID, DOMAIN, USUBJID)``
for domains without ``*SEQ`` such as ``DM``).

Prerequisites
-------------

* ``imednet[neo4j]`` installed:

  .. code-block:: bash

     # In your source checkout
     pip install "./packages/core[neo4j]" ./packages/plugins-sinks ./packages/plugins-workflows

Environment variables
---------------------

.. code-block:: bash

   export IMEDNET_API_KEY=...
   export IMEDNET_SECURITY_KEY=...      # required outside simulation mode
   export NEO4J_URI=bolt://localhost:7687
   export NEO4J_USER=neo4j
   export NEO4J_PASSWORD=...            # never hardcode
   export NEO4J_DATABASE=neo4j
   export IMEDNET_STUDY_KEY=MY_STUDY

.. literalinclude:: /../examples/neo4j_export.py
   :language: python

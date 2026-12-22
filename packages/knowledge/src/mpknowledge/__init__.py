"""Optional vault retrieval and remote memory ports."""

from .graph import GraphLayers, assemble_graph
from .graphiti import GraphitiAdapter, MemoryPort, MemoryQueryResult
from .vault import KnowledgePort, KnowledgeVault, Note, NoteMatch, NoteRecord, SyncResult

__all__ = [
    "GraphLayers", "GraphitiAdapter", "KnowledgePort", "KnowledgeVault",
    "MemoryPort", "MemoryQueryResult", "Note", "NoteMatch", "NoteRecord", "SyncResult",
    "assemble_graph",
]

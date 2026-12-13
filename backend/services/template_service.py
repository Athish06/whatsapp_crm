"""
Template service for managing message templates.
"""
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from motor.motor_asyncio import AsyncIOMotorDatabase
import uuid
import re


class TemplateService:
    """Service for message template operations."""
    
    def __init__(self, db: AsyncIOMotorDatabase):
        self.db = db
    
    @staticmethod
    def extract_placeholders(content: str) -> List[str]:
        """Extract placeholder variable names (handling {{var | fallback}} and {{#if var}})."""
        raw = re.findall(r"\{\{\s*(?:#if\s+)?([a-zA-Z0-9_]+)(?:\s*\|[^}]*)?\s*\}\}", content or "")
        seen = set()
        out = []
        for tok in raw:
            if tok and tok not in seen and not tok.startswith("if"):
                seen.add(tok)
                out.append(tok)
        return out

    @staticmethod
    def _normalize_segments(segment: Optional[str], segments: Optional[List[str]]) -> tuple[str, List[str]]:
        if segments:
            cleaned = [str(s).strip().lower() for s in segments if str(s).strip()]
            if "all" in cleaned or not cleaned:
                return "all", ["all"]
            return (cleaned[0] if len(cleaned) == 1 else "all"), cleaned
        seg = (segment or "all").strip().lower() or "all"
        return seg, [seg]
    
    async def create_template(
        self, 
        name: str, 
        content: str, 
        user_id: str,
        segment: str = "all",
        shop_id: Optional[str] = None,
        segments: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Create a new message template."""
        placeholders = self.extract_placeholders(content)
        norm_seg, norm_segs = self._normalize_segments(segment, segments)
        now_iso = datetime.now(timezone.utc).isoformat()
        
        template_doc = {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "shop_id": shop_id,
            "name": name,
            "content": content,
            "segment": norm_seg,
            "segments": norm_segs,
            "placeholders": placeholders,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        
        await self.db.templates.insert_one(template_doc)
        template_doc.pop("_id", None)
        return template_doc

    async def update_template(
        self,
        template_id: str,
        user_id: str,
        name: str,
        content: str,
        segment: str = "all",
        segments: Optional[List[str]] = None,
        shop_id: Optional[str] = None,
        update_shop_id: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Update a template in-place preserving its template UUID."""
        placeholders = self.extract_placeholders(content)
        norm_seg, norm_segs = self._normalize_segments(segment, segments)
        updates: Dict[str, Any] = {
            "name": name,
            "content": content,
            "segment": norm_seg,
            "segments": norm_segs,
            "placeholders": placeholders,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if update_shop_id:
            updates["shop_id"] = shop_id

        updated = await self.db.templates.find_one_and_update(
            {"id": template_id, "user_id": user_id},
            {"$set": updates},
            return_document=True,
            projection={"_id": 0},
        )
        return updated
    
    async def list_templates(self, user_id: str, shop_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List all templates for a user, optionally filtered by shop."""
        query = {"user_id": user_id}
        if shop_id:
            # Return templates for this shop OR global templates (no shop_id)
            query["$or"] = [{"shop_id": shop_id}, {"shop_id": None}, {"shop_id": {"$exists": False}}]
        templates = await self.db.templates.find(
            query,
            {"_id": 0}
        ).sort("created_at", -1).to_list(100)
        
        return templates
    
    async def get_template(
        self, 
        template_id: str, 
        user_id: str
    ) -> Optional[Dict[str, Any]]:
        """Get a specific template by ID."""
        template = await self.db.templates.find_one(
            {"id": template_id, "user_id": user_id},
            {"_id": 0}
        )
        return template
    
    async def delete_template(self, template_id: str, user_id: str) -> bool:
        """Delete a template."""
        result = await self.db.templates.delete_one(
            {"id": template_id, "user_id": user_id}
        )
        return result.deleted_count > 0

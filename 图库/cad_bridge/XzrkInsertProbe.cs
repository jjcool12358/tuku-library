using System;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;

[assembly: CommandClass(typeof(XzrkInsertProbe.InsertProbeCommands))]

namespace XzrkInsertProbe
{
    public class InsertProbeCommands
    {
        [CommandMethod("XZRKINSERTPROBE")]
        public void Run()
        {
            Document doc = Application.DocumentManager.MdiActiveDocument;
            Editor ed = doc.Editor;
            string path = Environment.GetEnvironmentVariable("XZRK_PROBE_DXF");
            if (string.IsNullOrWhiteSpace(path))
            {
                ed.WriteMessage("\nPROBE: missing XZRK_PROBE_DXF");
                return;
            }

            try
            {
                using (Database extDb = new Database(false, true))
                using (Database destDb = new Database(true, true))
                {
                    extDb.DxfIn(path, null);
                    ed.WriteMessage($"\nPROBE: INSBASE={extDb.Insbase}");

                    Extents3d sourceExtents = GetModelSpaceExtents(extDb);
                    ed.WriteMessage(
                        $"\nPROBE: SOURCE_MIN={sourceExtents.MinPoint} SOURCE_MAX={sourceExtents.MaxPoint}");

                    ObjectId blockId = destDb.Insert("PROBE_BLOCK", extDb, true);
                    BlockTableRecord block;
                    using (Transaction tr = destDb.TransactionManager.StartTransaction())
                    {
                        block = (BlockTableRecord)tr.GetObject(blockId, OpenMode.ForRead);
                        Extents3d blockExtents = GetBlockExtents(tr, block);
                        ed.WriteMessage(
                            $"\nPROBE: BLOCK_ORIGIN={block.Origin} BLOCK_MIN={blockExtents.MinPoint} BLOCK_MAX={blockExtents.MaxPoint}");
                        tr.Commit();
                    }

                    using (Transaction tr = destDb.TransactionManager.StartTransaction())
                    {
                        BlockTableRecord modelSpace = (BlockTableRecord)tr.GetObject(
                            SymbolUtilityServices.GetBlockModelSpaceId(destDb),
                            OpenMode.ForWrite);
                        using (BlockReference reference = new BlockReference(Point3d.Origin, blockId))
                        {
                            modelSpace.AppendEntity(reference);
                            tr.AddNewlyCreatedDBObject(reference, true);
                            Extents3d referenceExtents = reference.GeometricExtents;
                            ed.WriteMessage(
                                $"\nPROBE: REFERENCE_MIN={referenceExtents.MinPoint} REFERENCE_MAX={referenceExtents.MaxPoint}");
                        }
                        tr.Commit();
                    }
                }
            }
            catch (System.Exception ex)
            {
                ed.WriteMessage($"\nPROBE: FAILED={ex}");
            }
        }

        private static Extents3d GetModelSpaceExtents(Database db)
        {
            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                BlockTableRecord modelSpace = (BlockTableRecord)tr.GetObject(
                    SymbolUtilityServices.GetBlockModelSpaceId(db),
                    OpenMode.ForRead);
                Extents3d extents = GetBlockExtents(tr, modelSpace);
                tr.Commit();
                return extents;
            }
        }

        private static Extents3d GetBlockExtents(Transaction tr, BlockTableRecord record)
        {
            Extents3d result = default(Extents3d);
            bool hasData = false;
            foreach (ObjectId id in record)
            {
                Entity entity = tr.GetObject(id, OpenMode.ForRead) as Entity;
                if (entity == null) continue;
                try
                {
                    Extents3d extents = entity.GeometricExtents;
                    if (!hasData)
                    {
                        result = extents;
                        hasData = true;
                    }
                    else
                    {
                        result.AddExtents(extents);
                    }
                }
                catch
                {
                }
            }
            return result;
        }
    }
}

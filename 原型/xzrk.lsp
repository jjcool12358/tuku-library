;;; ============================================================
;;;  xzrk —— 框选存入图库（新增入库）
;;;  AutoCAD 2014 ~ 2026 通用（纯 AutoLISP，无需编译、无需安装）
;;; ============================================================
;;;
;;;  用法
;;;  ----
;;;  1. 加载：把本文件直接拖进 AutoCAD 绘图区（当次有效）
;;;           或 APPLOAD 选择本文件，勾选"启动时加载"（长期有效）
;;;  2. 框选要入库的图元（也可以先框选再输命令）
;;;  3. 输入 xzrk 回车
;;;  4. 提示基点：直接回车 = 选中范围左下角；点一下 / 输坐标 = 用你给的；
;;;     输 S 回车 = 设置入库目录（弹文件夹选择框），设置完回到基点提示
;;;  5. 想只改目录不入库：输 xzrk 后不选任何对象、直接回车，
;;;     在选项提示处输 S 即可设置
;;;  6. 首次使用弹文件夹选择框，选一次入库目录，之后自动记住
;;;  7. 完成。文件名按时间戳自动生成，CAD 里不需要输入名称；
;;;     大样图块的名称统一在图库软件里修改和编辑。
;;;  8. 反向取用：在图库软件里点「插入到 CAD」，然后回 CAD 输 xzdc，
;;;     逐个指定插入点（直接回车 = 当前视图中心；输 S 跳过该项）。
;;;     插入成功的块自动移出「待插入」队列。
;;;
;;;  ★ 关于"选择对象:"提示处按 S 无效的说明 ★
;;;  ---------------------------------------------------------------
;;;  ssget 的选择提示由 AutoCAD 内核接管，AutoLISP 无法在其上挂自定义
;;;  关键字（initget 对 ssget 无效，这是语言层面的限制）。所以 S 放在
;;;  基点提示处（getpoint 支持 initget）和空回车后的选项菜单两处。
;;;
;;;  ★ 命名策略 ★
;;;  脚本只写"占位文件名"（XZRK + 入库时间），它只是磁盘上的唯一标识，
;;;  不是给用户看的名字。图库软件在数据库里维护可编辑的 display_name，
;;;  改名只改数据库、不动磁盘文件——否则文件引用、缩略图缓存、内容哈希
;;;  去重都要跟着失效。见 图库管理软件开发计划.md 第 3 节。
;;;
;;;  ★ 本版与之前版本的根本区别：不再用 command 去喂 -WBLOCK 的提示 ★
;;;  ---------------------------------------------------------------
;;;  之前 5 轮失败都出在同一处——"输入现有块名"提示处按回车：
;;;    一次传整串，空字符串 "" 不被当作 ENTER；
;;;    分步用 (command) 发回车，命令又被提前结束。
;;;  本版改成全程无提示的 ActiveX 路线：
;;;    vla-Wblock（AutoCAD 自己的写块引擎，写临时 DWG）
;;;      → 打开该 DWG → 用 INSBASE 写入基点 → SaveAs 成 DXF 2007
;;;  这条链路上没有任何命令行提示，也就没有"回车按不下去"的问题。
;;; ============================================================

(vl-load-com)   ; 必须：vla-* 与 COM 全靠它

;; 37 = ac2007_dxf（AcSaveAsType 枚举），即 DXF 2007 / AC1021
(setq *XZRK-DXF2007* 37)

;; ---- 递归建目录（vl-mkdir 一次只能建一级）----
(defun xzrk:ensure (p / parent)
  (cond
    ((or (null p) (= p "")) nil)
    ((vl-file-directory-p p) p)
    (t
     (setq parent (vl-filename-directory p))
     (if (and parent (/= parent "") (/= parent p))
       (xzrk:ensure parent)
     )
     (if (not (vl-file-directory-p p)) (vl-mkdir p))
     (vl-file-directory-p p)
    )
  )
)

;; ---- 跨进程共享：CAD 与图库程序通过 %APPDATA%\XZRK-Tuku\inbox.txt 通信 ----
;; 为什么不用 (setenv)：AutoLISP 的 setenv 写在 AutoCAD 自己的注册表 profile 里，
;; 图库程序（Python）读不到；系统环境变量 APPDATA 双方都能读到，用它拼固定路径最稳。
(defun xzrk:shared-file ( / appdata)
  (setq appdata (getenv "APPDATA"))
  (if (or (not appdata) (= appdata ""))
    (setq appdata (getenv "USERPROFILE")))
  (if (or (not appdata) (= appdata ""))
    nil
    (strcat (vl-string-right-trim "\\/" appdata) "\\XZRK-Tuku\\inbox.txt"))
)

(defun xzrk:shared-read ( / f p line)
  (setq p (xzrk:shared-file))
  (setq line nil)
  (if (and p (setq f (open p "r")))
    (progn
      (setq line (vl-string-trim " \t" (read-line f)))
      (close f)
      (if (= line "") (setq line nil))
    )
  )
  line
)

(defun xzrk:shared-write (val / f p dir)
  (setq p (xzrk:shared-file))
  (if (not p)
    nil
    (progn
      (setq dir (vl-filename-directory p))
      (xzrk:ensure dir)
      (setq f (open p "w"))
      (write-line val f)
      (close f)
      val
    )
  )
)

;; ---- 路径拼接：统一反斜杠（混合分隔符在文件名提示上不保险）----
(defun xzrk:join (d f / n)
  (strcat (vl-string-right-trim "\\/" d) "\\" f)
)

;; ---- AutoCAD 主窗口句柄，用作弹框的父窗口（失败退回 0）----
;; AcadApplication 没有 HWND 属性，要用活动文档的
(defun xzrk:hwnd ( / r)
  (setq r
    (vl-catch-all-apply
      '(lambda ()
         (vla-get-hwnd (vla-get-activedocument (vlax-get-acad-object))))))
  (if (or (vl-catch-all-error-p r) (null r) (= r 0)) 0 r)
)

;; ---- 弹出文件夹选择框；取消或失败返回 nil ----
(defun xzrk:browse ( / sh fld res)
  (setq res
    (vl-catch-all-apply
      '(lambda ()
         (setq sh (vlax-create-object "Shell.Application"))
         (setq fld
           (vlax-invoke sh 'BrowseForFolder
             (xzrk:hwnd)
             "请选择入库文件夹（选一次，以后自动记住）"
             65))                    ; 65 = 只返回真实目录 + 允许新建
         (if fld
           (vlax-get-property (vlax-get-property fld 'Self) 'Path)
         )
       )
    )
  )
  (if sh (vl-catch-all-apply 'vlax-release-object (list sh)))
  (if (or (vl-catch-all-error-p res) (null res)) nil res)
)

;; ---- 设置入库目录：弹框选择，写回环境变量（取消则不动）----
;; 供两处调用：基点提示处按 S；未选对象回车后的选项菜单
(defun xzrk:setdir ( / p)
  (setq p (xzrk:browse))
  (if (and p (xzrk:ensure p))
    (progn
      (xzrk:shared-write p)
      (princ (strcat "\n[xzrk] 入库目录已设置为: " p))
      p
    )
    (princ "\n[xzrk] 已取消，入库目录未更改。")
  )
)

;; ---- 取入库目录：环境变量 -> 失效则弹框 -> 记住 ----
(defun xzrk:inbox ( / p)
  (setq p (xzrk:shared-read))
  (if (not (xzrk:ensure p))
    (progn
      (setq p (xzrk:browse))
      (if (and p (xzrk:ensure p))
        (progn (xzrk:shared-write p) p)
        nil                                  ; 用户取消
      )
    )
    p
  )
)

;; ---- 求选择集整体包围盒左下角（WCS）----
(defun xzrk:bbox (ss / i e obj pmin pmax mn mx ok)
  (setq i 0 mn nil mx nil)
  (repeat (sslength ss)
    (setq e   (ssname ss i)
          i   (1+ i)
          obj (vlax-ename->vla-object e))
    (setq ok
      (not
        (vl-catch-all-error-p
          (vl-catch-all-apply
            '(lambda () (vla-getboundingbox obj 'pmin 'pmax))))))
    (if ok
      (progn
        (setq pmin (vlax-safearray->list pmin)
              pmax (vlax-safearray->list pmax))
        ;; 跳过无限长实体（RAY / XLINE / 构造线）的离谱坐标
        (if (and (< (abs (car pmin)) 1.0e8)
                 (< (abs (car pmax)) 1.0e8))
          (if mn
            (setq mn (mapcar 'min mn pmin)
                  mx (mapcar 'max mx pmax))
            (setq mn pmin
                  mx pmax)
          )
        )
      )
    )
  )
  mn
)

;; ---- 点 -> "x,y,z" 字符串（兜底路线用）----
(defun xzrk:ptstr (p / z)
  (setq z (if (caddr p) (caddr p) 0.0))
  (strcat (rtos (car p) 2 8) ","
          (rtos (cadr p) 2 8) ","
          (rtos z 2 8))
)

;; ---- 命名已移到图库端：脚本不再询问名称，也不再净化用户输入 ----
;; 自动生成的时间戳名不含任何非法字符，原来的名称净化函数已删除。

;; ---- 清空挂起的命令：连发回车直到命令结束（最多 6 次）----
(defun xzrk:flush ( / i)
  (setq i 0)
  (while (and (> (getvar "CMDACTIVE") 0) (< i 6))
    (command "")
    (setq i (1+ i))
  )
  i
)

;; ---- 由普通选择集构造 VLA SelectionSet 对象 ----
;; vla-Wblock 要的是 SelectionSet 对象（VLA），不是 (ssget) 返回的
;; 图元名选择集，必须显式转换：建命名集合 + AddItems(对象数组)
(defun xzrk:vss (doc ss / ssets sset arr n i)
  (setq ssets (vla-get-SelectionSets doc))
  ;; 清掉上次可能残留的同名集合
  (if (not (vl-catch-all-error-p
             (vl-catch-all-apply 'vla-Item (list ssets "XZRK"))))
    (vl-catch-all-apply 'vla-Delete (list (vla-Item ssets "XZRK")))
  )
  (setq sset (vl-catch-all-apply 'vla-Add (list ssets "XZRK")))
  (if (or (vl-catch-all-error-p sset) (null sset))
    nil
    (progn
      (setq n (sslength ss)
            arr (vlax-make-safearray vlax-vbObject (cons 0 (1- n)))
            i 0)
      (repeat n
        (vlax-safearray-put-element arr i
          (vlax-ename->vla-object (ssname ss i)))
        (setq i (1+ i))
      )
      (if (vl-catch-all-error-p
            (vl-catch-all-apply 'vla-AddItems (list sset arr)))
        nil
        sset
      )
    )
  )
)

;; ---- 判断文件是不是 DXF：DXF 第二行是 SECTION ----
;; 判不出来就按"不是 DXF"处理，宁可走 DWG 分支也不要把 DWG 改名成 .dxf
(defun xzrk:isdxf (p / f l2 r)
  (setq r nil)
  (if (setq f (open p "r"))
    (progn
      (read-line f)
      (setq l2 (read-line f))
      (close f)
      (if (and l2 (= (vl-string-trim " " l2) "SECTION"))
        (setq r T)
      )
    )
  )
  r
)

;; ---- 炸开临时文档里所有块参照（含嵌套），供平移前使用 ----
;; 为什么需要：vla-Wblock 会把"框选到的块参照"连同块定义一起导出。
;; 若只平移顶层插入点，块定义内部的坐标偏移不会归零（实测总说明-004/003
;; 偏 ~55mm）。先炸成平铺实体再平移，图形左下角才真正落到 (0,0)。
;; 在临时文件里操作，不影响用户原图。
(defun xzrk:explode-all (ndoc / msp obj ex round)
  (setq msp (vla-get-ModelSpace ndoc))
  (setq round 0)
  (while (< round 8)
    (setq obj nil)
    (vlax-for e msp
      (if (and (null obj)
               (= (vla-get-ObjectName e) "AcDbBlockReference"))
        (setq obj e)))
    (if (null obj)
      (setq round 8)
      (progn
        (setq ex (vl-catch-all-apply 'vla-Explode (list obj)))
        ;; 炸成功就删掉原块参照；炸不开（非均匀缩放/镜像/动态块）
        ;; 也跳过，避免同一对象死循环（round 上限兜底）
        (if (not (vl-catch-all-error-p ex))
          (vl-catch-all-apply 'vla-Delete (list obj)))
        (setq round (1+ round))
      )
    )
  )
  nil
)

;; ============================================================
;;  主路线：vla-Wblock → 打开 → 写 INSBASE → SaveAs DXF 2007
;;  全程无命令行提示。返回 ("DXF" 路径) / ("DWG" 临时文件路径) / nil
;; ============================================================
(defun xzrk:viawblock (path basew ss / acad doc docs tmp sset ok ndoc err)
  (setq acad (vlax-get-acad-object)
        doc  (vla-get-ActiveDocument acad)
        docs (vla-get-Documents acad))
  (setq tmp (xzrk:join (getvar "TEMPPREFIX") "xzrk_tmp.dwg"))
  (if (vl-file-size tmp) (vl-file-delete tmp))

  ;; 1) 用 AutoCAD 自己的写块引擎写出临时 DWG
  ;;    它带走的图层/线型/文字样式与 WBLOCK 命令完全一致
  (setq ok nil)
  (setq sset (xzrk:vss doc ss))
  (if sset
    (progn
      (setq err (vl-catch-all-apply 'vla-Wblock (list doc tmp sset)))
      (if (and (not (vl-catch-all-error-p err)) (vl-file-size tmp))
        (setq ok T)
      )
      (vl-catch-all-apply 'vla-Delete (list sset))
    )
  )

  (cond
    ((not ok) nil)

    ;; 2) 单文档模式（SDI=1）开不了第二个文档，交 DWG 给程序侧转
    ((= (getvar "SDI") 1) (list "DWG" tmp))

    ;; 3) 打开临时 DWG：先炸开嵌套块参照，再把整个图形平移，
    ;;    使基点落到 (0,0,0)，最后存。这样 INSERT 该文件时插入点=基点，
    ;;    两条路线（DXF/DWG）都正确。
    ;;    此前只写 INSBASE 的做法有坑：SaveAs 失败时交付的 tmp
    ;;    是没保存过 INSBASE 的原始文件（实测基点信息全丢）；
    ;;    后来改成"只移顶层插入点"，对嵌套块仍有 ~55mm 残留，
    ;;    故现在先炸开再平移。
    (t
     (setq ndoc (vl-catch-all-apply 'vla-Open (list docs tmp)))
     (if (or (vl-catch-all-error-p ndoc) (null ndoc))
       (list "DWG" tmp)
       (progn
         ;; 炸开嵌套块（临时文件内，不动原图）
         (xzrk:explode-all ndoc)
         ;; 平移：所有实体从基点移到原点（WCS）
         (foreach spc (list (vla-get-ModelSpace ndoc) (vla-get-PaperSpace ndoc))
           (vlax-for obj spc
             (vl-catch-all-apply 'vla-Move
               (list obj
                     (vlax-3d-point (car basew) (cadr basew) (caddr basew))
                     (vlax-3d-point 0.0 0.0 0.0))))
         )
         (vl-catch-all-apply 'vla-SetVariable
           (list ndoc "INSBASE" (vlax-3d-point 0.0 0.0 0.0)))
         ;; 先把平移结果存回 tmp：SaveAs 失败交付的 DWG 也已带平移
         (vl-catch-all-apply 'vla-Save (list ndoc))
         (setq err (vl-catch-all-apply 'vla-SaveAs
                     (list ndoc path *XZRK-DXF2007*)))
         (vl-catch-all-apply 'vla-Close (list ndoc :vlax-false))
         (vl-catch-all-apply 'vla-Activate (list doc))
         (if (and (not (vl-catch-all-error-p err)) (xzrk:isdxf path))
           (progn
             (if (vl-file-size tmp) (vl-file-delete tmp))   ; 临时 DWG 用完就删
             (list "DXF" path)
           )
           (list "DWG" tmp)
         )
       )
     )
    )
  )
)

;; ============================================================
;;  兜底路线：命令式 -WBLOCK / -DXFOUT（主路线失败才走）
;;  返回 T / nil。这里才需要 DefaultFormatForSave
;; ============================================================
(defun xzrk:viacmd (path base ss / oldfmt tries tr ok)
  (setq oldfmt (getenv "DefaultFormatForSave"))
  (setenv "DefaultFormatForSave" (itoa *XZRK-DXF2007*))
  (setq tries
    (list
      '(lambda () (command "_.-WBLOCK" path "" base ss ""))
      '(lambda () (vl-cmdf "_.-WBLOCK" path "" base ss ""))
      '(lambda () (vl-cmdf "_.-DXFOUT" path "6" "_O" ss ""))
    )
  )
  (setq ok nil)
  (foreach tr tries
    (if (not ok)
      (progn
        (xzrk:flush)
        (vl-catch-all-apply tr)
        (xzrk:flush)
        (if (and (vl-file-size path) (> (vl-file-size path) 0))
          (setq ok T)
        )
      )
    )
  )
  (setenv "DefaultFormatForSave" (if oldfmt oldfmt "1"))
  ok
)

;; ============================================================
;;  共用流程：自动生成占位文件名 → 防重名 → 导出 → 反馈
;; ============================================================
(defun xzrk:export (ss base / dir oldfd oldcd olddyn name path i basew res dst)
  (if (not (setq dir (xzrk:inbox)))
    (princ "\n[xzrk] 已取消：没有选择入库文件夹。")
    (progn
      ;; 名称：CAD 端不询问，按入库时间生成占位名（固定 14 位，可排序）。
      ;; 真正给用户看的名字由图库软件在数据库里编辑，磁盘文件名保持不变。
      ;; 截断到秒是为了让名字长度固定、按时间排序正确，不受小数秒影响。
      (setq name
        (strcat "XZRK"
          (substr (vl-string-subst "" "." (rtos (getvar "cdate") 2 6)) 1 14)))

      ;; 防重名：同一秒内连续入库会撞名，追加 _2 _3（用 vl-file-size，
      ;; findfile 对中文完整路径不稳）
      (setq path (xzrk:join dir (strcat name ".dxf"))
            i    1)
      (while (vl-file-size path)
        (setq i    (1+ i)
              path (xzrk:join dir (strcat name "_" (itoa i) ".dxf")))
      )

      ;; 基点：base 是 UCS，INSBASE 要 WCS
      (setq basew (trans base 1 0))

      (princ (strcat "\n[xzrk] 写入: " path))

      (setq oldfd (getvar "FILEDIA"))
      (setq oldcd (getvar "CMDDIA"))
      (setq olddyn (getvar "DYNMODE"))
      (setvar "FILEDIA" 0)
      (setvar "CMDDIA" 0)
      (setvar "DYNMODE" 0)

      (setq res (xzrk:viawblock path basew ss))

      (setvar "DYNMODE" olddyn)
      (setvar "CMDDIA" oldcd)
      (setvar "FILEDIA" oldfd)

      (cond
        ;; 主路线成功
        ((and res (= (car res) "DXF"))
         (princ (strcat "\n[xzrk] 已存入: " (cadr res)
                        "\n[xzrk] 基点已写入 INSBASE: "
                        (rtos (car basew) 2 2) ", "
                        (rtos (cadr basew) 2 2)
                        "\n[xzrk] 名称请在图库里修改（此文件名为占位名）"))
        )

        ;; 主路线写成了 DWG（单文档模式，或打开失败）：交给程序侧转换
        ((and res (= (car res) "DWG"))
         (setq dst (strcat (substr path 1 (- (strlen path) 4)) ".dwg"))
         (if (vl-file-size dst) (vl-file-delete dst))
         (if (vl-file-rename (cadr res) dst)
           (princ (strcat "\n[xzrk] 已存入（DWG，需程序侧转 DXF）: " dst
                          "\n[xzrk] 原因：当前为单文档模式(SDI=1)或无法打开临时图形。"
                          "\n[xzrk] 名称请在图库里修改（此文件名为占位名）"))
           (princ (strcat "\n[xzrk] 临时文件改名失败: " (cadr res)))
         )
        )

        ;; 主路线失败，走命令式兜底
        ((xzrk:viacmd path base ss)
         (princ (strcat "\n[xzrk] 已存入（兜底写法）: " path
                        "\n[xzrk] 名称请在图库里修改（此文件名为占位名）"))
        )

        (t
         (princ (strcat "\n[xzrk] 导出失败。"
                        "\n[xzrk] CAD 版本: " (getvar "ACADVER")
                        "  SDI: " (itoa (getvar "SDI"))
                        "  命令状态: " (itoa (getvar "CMDACTIVE"))
                        "\n[xzrk] 目标路径: " path
                        "\n[xzrk] 请按 F2 把从 xzrk 开始的内容发给我。"))
        )
      )
    )
  )
  (princ)
)

;; ============================================================
;;  xzrk：框选 -> 基点(回车=左下角 / S=设置目录) -> 导出（名称自动）
;;  未选任何对象直接回车：进入选项菜单，可单独设置目录
;; ============================================================
;; ---- 基点输入：回车=左下角；按 S 先设置目录再回来 ----
;; getpoint 受 initget 影响：关键字返回字符串(type 'STR)、点返回表、
;; 回车返回 nil，三种情况正好分开处理。
;; 用递归而不是跳转：设置完目录后回到这里重新问基点，用户连按两次 S
;; 也只是多一层递归，无副作用。
(defun xzrk:getbase (ss / base bb)
  (initget "Set 设置")
  (setq base
    (getpoint "\n指定基点或 [设置目录(S)] [直接回车 = 选中范围左下角]: "))
  (cond
    ;; 输了 S / "设置"：先换目录，回来重新问基点
    ((and base (= (type base) 'STR))
     (xzrk:setdir)
     (xzrk:getbase ss)
    )
    ;; 用户点选 / 输坐标：原样使用（当前 UCS）
    (base base)
    ;; 回车：选中范围左下角
    ((setq bb (xzrk:bbox ss))
     (setq base (trans bb 0 1))                 ; WCS -> 当前 UCS
     (princ (strcat "\n[xzrk] 基点取左下角: "
                    (rtos (car bb) 2 2) ", "
                    (rtos (cadr bb) 2 2)))
     base
    )
    ;; 围绕盒算不出来（如全是构造线）：回退原点
    (t (setq base (trans '(0.0 0.0 0.0) 0 1))
       (princ "\n[xzrk] 无法计算包围盒，基点回退为 (0,0,0)")
       base
    )
  )
)

(defun c:XZRK ( / ss kw)
  (if (not (setq ss (ssget "_I")))   ; 先取"先框选再输命令"的选择集
    (setq ss (ssget))                ; 没有则提示框选；直接回车返回 nil
  )
  (cond
    ;; 未选对象：选项菜单——改目录不该强迫用户先框选东西
    ((not ss)
     (initget "Set 设置")
     (setq kw (getword "\n[xzrk] 未选择对象。[设置入库目录(S)/退出] <退出>: "))
     (if kw
       (xzrk:setdir)
       (princ "\n[xzrk] 已退出。可先框选，再输入 xzrk 入库。")
     )
    )
    ;; 正常入库流程：基点提示处也可按 S
    (t
     (xzrk:export ss (xzrk:getbase ss))
    )
  )
  (princ)
)

;;; ============================================================
;;;  xzdc —— 从图库插入（拉取式，与 xzrk 相对）
;;;  在图库网页上点「插入到 CAD」后，块被放到 <入库目录>\待插入\，
;;;  回到 CAD 输 xzdc，逐个指定插入点（回车=当前视图中心）。
;;;  插入成功的块自动移出队列。
;;; ============================================================
(defun c:XZDC ( / inbox qdir files full pt r doc sp)
  (setq inbox (xzrk:shared-read))
  (cond
    ;; 1. 没设过入库目录
    ((not (and inbox (/= inbox "") (vl-file-directory-p inbox)))
     (princ "\n[xzdc] 未找到入库目录，请先运行一次 xzrk 并按 S 设置。")
    )
    ;; 2. 队列目录不存在或为空
    ((progn
       (setq qdir (strcat (vl-string-right-trim "\\/" inbox) "\\待插入"))
       (or (not (vl-file-directory-p qdir))
           (not (setq files
                  (vl-remove-if-not
                    '(lambda (x)
                       (member (strcase (vl-filename-extension x))
                               '(".DWG" ".DXF")))
                    (vl-directory-files qdir))))
       )
     )
     (princ "\n[xzdc] 待插入队列为空。请先在图库网页上点「插入到 CAD」。")
    )
    ;; 3. 逐个插入：插入点自己点，回车=视图中心，S=跳过这一个
    (t
     (setq doc (vla-get-ActiveDocument (vlax-get-acad-object)))
     ;; 模型/图纸空间：ActiveSpace=1 是模型空间（acModelSpace）
     (setq sp (vla-get-ModelSpace doc))
     (if (and (= 0 (vl-catch-all-apply 'vla-get-ActiveSpace (list doc))))
       (setq sp (vla-get-PaperSpace doc))
     )
     (foreach f files
       (setq full (strcat qdir "\\" f))
       (princ (strcat "\n[xzdc] 待插入: " f))
       (initget "Skip 跳过")
       (setq pt (getpoint "\n指定插入点 [跳过(S)] <回车 = 当前视图中心>: "))
       (cond
         ;; 按 S / "跳过"：不插，文件留在队列里下次再插
         ((and pt (= (type pt) 'STR))
          (princ "\n[xzdc] 已跳过，文件保留在队列中。")
         )
         (t
          ;; 回车 -> 视图中心（VIEWCTR 是 UCS 坐标，转 WCS）
          (if (null pt)
            (setq pt (getvar "VIEWCTR"))
          )
          ;; getpoint 给的是 UCS 坐标，vla-InsertBlock 要 WCS，统一转一次
          (setq pt (trans (list (car pt) (cadr pt) (if (caddr pt) (caddr pt) 0.0)) 1 0))
          (setq r
            (vl-catch-all-apply
              '(lambda ()
                 (vla-InsertBlock sp
                   (vlax-3d-point pt) full 1.0 1.0 1.0 0.0))))
          (if (vl-catch-all-error-p r)
            (princ "\n[xzdc] 插入失败（版本或文件问题），文件保留在队列中。")
            (progn
              (vl-file-delete full)
              (princ "\n[xzdc] 已插入，并移出队列。")
            )
          )
         )
       )
     )
    )
  )
  (princ)
)

(princ "\n[xzrk] 已加载。框选后输 xzrk 入库；基点处回车=左下角、S=设置目录；空回车=选项菜单。")
(princ "\n[xzdc] 已加载。图库里点「插入到 CAD」后，回 CAD 输 xzdc 完成插入。")
(princ)
